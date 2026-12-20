"""Tickets térmicos opcionales: una impresora ESC/POS por puesto, sólo cuando se piden (MOST-32).

El ticket es un detalle comercial, no una factura. Se arma con la copia local de la venta y no toca la
venta, el cobro ni la factura: imprimir, fallar o reintentar sólo deja una marca de impresión local.

La configuración vive en `ticket.json`, junto al perfil de la netbook. Sin ese archivo, o con
`"activo": false`, Mostral sigue cobrando igual y el botón de imprimir queda deshabilitado.

    {"activo": true, "impresora": "POS-58", "ancho": 32, "codigo": "cp858", "corte": true}

`impresora` es el nombre de la cola de Windows (controlador "Generic / Text Only" o el del fabricante,
que acepte datos RAW). Para ensayos, `"archivo:C:/ruta/tickets"` escribe cada trabajo en esa carpeta.
"""

import json
import os
import textwrap
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Lock
from uuid import uuid4

from mostrador.arca import _timestamp
from mostrador.cart import money

CONFIG_NAME = "ticket.json"
WIDTHS = (32, 42, 48)  # 58 mm, 80 mm con fuente B reducida y 80 mm.
CODEPAGES = {"cp858": 19, "cp850": 2, "cp437": 0}  # ESC t n
METHODS = {"cash": "Efectivo", "mercado_pago": "Mercado Pago", "on_account": "Fiado",
           "debit": "Débito", "credit_card": "Crédito", "transfer": "Transferencia"}
INIT, BOLD_ON, BOLD_OFF, CENTER, LEFT = b"\x1b@", b"\x1bE\x01", b"\x1bE\x00", b"\x1ba\x01", b"\x1ba\x00"
FEED_AND_CUT = b"\x1bd\x04\x1dV\x42\x00"
FILE_PREFIX = "archivo:"
_PRINT_LOCK = Lock()


class TicketError(RuntimeError):
    """El ticket no se pudo imprimir. La venta ya está guardada y no cambia."""


class PaperOut(TicketError):
    pass


@dataclass(frozen=True)
class TicketConfig:
    printer: str
    width: int = 32
    codepage: str = "cp858"
    cut: bool = True


def load_config(path: Path) -> TicketConfig | None:
    """Lee `ticket.json`. Devuelve None si el puesto no tiene impresora de tickets."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise TicketError(f"No se pudo leer {path.name}: revisá el archivo.") from error
    if not isinstance(raw, dict) or raw.get("activo") is not True:
        return None
    printer, width = raw.get("impresora"), raw.get("ancho", 32)
    codepage, cut = raw.get("codigo", "cp858"), raw.get("corte", True)
    if (not isinstance(printer, str) or not 1 <= len(printer.strip()) <= 260 or type(width) is not int
            or width not in WIDTHS or not isinstance(codepage, str) or codepage not in CODEPAGES or not isinstance(cut, bool)):
        raise TicketError(f"Revisá {path.name}: impresora, ancho (32, 42 o 48), código (cp858, cp850 o cp437) y corte.")
    return TicketConfig(printer.strip(), width, codepage, cut)


def create_ticket_schema(db):
    db.execute("""
        CREATE TABLE ticket_print (
            operation_id TEXT PRIMARY KEY NOT NULL,
            copies INTEGER NOT NULL DEFAULT 0, last_printed_at TEXT, last_error TEXT
        )
    """)


def _plain(text):
    return " ".join(str(text).split())


def _quantity(line):
    if line["kind"] == "weight":
        basis = "100 g" if line["price_basis_grams"] == 100 else "kg"
        return f"{line['net_grams']} g x {money(Decimal(line['reference_price']))}/{basis}"
    if line["kind"] == "unit":
        units = line["units"]
        reference = line.get("reference_price")
        return f"{units} u." + (f" x {money(Decimal(reference))}" if reference is not None else "")
    return "1 u."


def _row(left, right, width):
    space = width - len(right)
    if len(left) >= space:
        return [*textwrap.wrap(left, width), *textwrap.wrap(right.rjust(width), width)]
    return [left + right.rjust(width - len(left))]


def ticket_lines(sale, width, *, copy_number=1, business="Dulce y Salado"):
    """Texto del ticket, línea por línea, sin exceder `width` caracteres."""
    if type(width) is not int or width not in WIDTHS:
        raise ValueError("Ancho de ticket no admitido")
    occurred = _timestamp(sale["occurred_at"]).astimezone()
    lines = [("center", part) for part in textwrap.wrap(_plain(business), width)]
    lines.extend([("center", "Detalle de venta"), ("center", "No válido como factura")])
    if copy_number > 1:
        lines.append(("center", f"REIMPRESIÓN {copy_number - 1}"))
    lines.append(("left", "-" * width))
    lines.append(("left", f"Fecha {occurred:%d/%m/%Y %H:%M}"))
    identifier = f"Venta {sale['operation_id']}"
    lines.extend(("left", part) for part in textwrap.wrap(identifier, width, break_on_hyphens=False))
    lines.append(("left", "-" * width))
    for item in sale["lines"]:
        description = _plain(item["description"]) or _plain(item.get("category", "")) or "Varios"
        lines.extend(("left", part) for part in textwrap.wrap(description, width))
        lines.extend(("left", part) for part in _row("  " + _quantity(item), money(Decimal(item["amount"])), width))
    lines.append(("left", "-" * width))
    lines.extend(("bold", part) for part in _row("TOTAL", money(Decimal(sale["total"])), width))
    for payment in sale.get("payments") or ():
        label = METHODS.get(payment["method"], _plain(payment["method"]))
        lines.extend(("left", part) for part in _row(label, money(Decimal(payment["amount"])), width))
        if payment["method"] == "cash" and Decimal(payment.get("change") or 0) > 0:
            lines.extend(("left", part) for part in _row("  Pagó", money(Decimal(payment["tendered"])), width))
            lines.extend(("left", part) for part in _row("  Vuelto", money(Decimal(payment["change"])), width))
    lines.extend((("left", ""), ("center", "Gracias por su compra")))
    return lines


def preview(sale, config, *, copy_number=1):
    lines = []
    for style, text in ticket_lines(sale, config.width, copy_number=copy_number):
        text = encode(text, config.codepage).decode(config.codepage)
        lines.append(text.center(config.width).rstrip() if style == "center" else text)
    return "\n".join(lines)


def encode(text, codepage):
    """Codifica cada carácter visible en un byte, sin insertar comandos de la impresora."""
    out = bytearray()
    for char in text:
        if unicodedata.category(char) == "Cc":
            out += b"?"
            continue
        try:
            out += char.encode(codepage)
        except UnicodeEncodeError:
            plain = unicodedata.normalize("NFKD", char).encode("ascii", "ignore")
            out += plain if len(plain) == 1 else b"?"
    return bytes(out)


def escpos(sale, config, *, copy_number=1):
    return encode_lines(ticket_lines(sale, config.width, copy_number=copy_number), config)


def encode_lines(lines, config):
    data = bytearray(INIT + b"\x1bt" + bytes((CODEPAGES[config.codepage],)))
    data += b"\x1bM" + bytes((1 if config.width == 42 else 0,))
    for style, text in lines:
        data += CENTER if style == "center" else LEFT
        data += BOLD_ON if style == "bold" else b""
        data += encode(text, config.codepage) + b"\n"
        data += BOLD_OFF if style == "bold" else b""
    data += LEFT + (FEED_AND_CUT if config.cut else b"\x1bd\x04")
    return bytes(data)


class FilePrinter:
    """Impresora virtual para ensayos: cada trabajo es un archivo .bin en la carpeta indicada."""

    def __init__(self, folder):
        self.folder = Path(folder)

    def send(self, document, data):
        if (self.folder / "SIN-PAPEL").exists():
            raise PaperOut("La impresora de tickets no tiene papel. Cambiá el rollo y reintentá.")
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
            target = self.folder / f"{stamp}-{document}-{uuid4().hex[:6]}.bin"
            partial = target.with_suffix(".tmp")
            partial.write_bytes(data)
            os.replace(partial, target)
        except OSError as error:
            raise TicketError("No se pudo escribir el ticket en la impresora virtual.") from error


def printer_for(config):
    if config.printer.casefold().startswith(FILE_PREFIX):
        return FilePrinter(config.printer[len(FILE_PREFIX):])
    from mostrador.windows_ticket import WindowsRawPrinter
    return WindowsRawPrinter(config.printer)


class TicketPrinter:
    """Imprime por pedido y deja una marca local. Nunca reintenta por su cuenta."""

    def __init__(self, drafts, config, *, printer=None):
        self.drafts = drafts
        self.config = config
        self.printer = printer or printer_for(config)

    def copies(self, operation_id):
        with closing(self.drafts.connect()) as db:
            row = db.execute("SELECT copies FROM ticket_print WHERE operation_id = ?", (operation_id,)).fetchone()
        return row[0] if row else 0

    def preview(self, sale):
        return preview(sale, self.config, copy_number=self.copies(sale["operation_id"]) + 1)

    def print(self, sale):
        if not _PRINT_LOCK.acquire(blocking=False):
            raise TicketError("Hay otro ticket en curso. Esperá a que termine antes de imprimir.")
        try:
            return self._print(sale)
        finally:
            _PRINT_LOCK.release()

    def _print(self, sale):
        operation_id = sale["operation_id"]
        copy_number = self.copies(operation_id) + 1
        data = escpos(sale, self.config, copy_number=copy_number)
        try:
            self.printer.send(f"Mostral Ticket {operation_id}", data)
        except TicketError as error:
            self._mark(operation_id, error=str(error))
            raise
        self._mark(operation_id)
        return copy_number

    def _mark(self, operation_id, *, error=None):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self.drafts.connect()) as db, db:
            db.execute("""
                INSERT INTO ticket_print (operation_id, copies, last_printed_at, last_error)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(operation_id) DO UPDATE SET
                    copies = copies + excluded.copies,
                    last_printed_at = coalesce(excluded.last_printed_at, last_printed_at),
                    last_error = excluded.last_error
            """, (operation_id, 0 if error else 1, None if error else now, error))


def print_closing(drafts, report, *, printer=None):
    from mostrador.cash import closing_lines

    config = load_config(drafts.path.with_name(CONFIG_NAME))
    if not config:
        raise TicketError(f"Configurá la impresora del puesto en {CONFIG_NAME}.")
    shift = report["shift"]
    title = "Cierre de caja" if shift["status"] == "closed" else "Resumen provisional"
    lines = [("center", title), ("center", shift["business_date"])]
    for line in ["Turno " + shift["shift_id"], *closing_lines(report)]:
        style = "bold" if line.startswith(("Ventas brutas", "Contado", "Movimientos", "Correcciones")) else "left"
        lines.extend((style, part) for part in textwrap.wrap(_plain(line).replace("−", "-"), config.width))
    if not _PRINT_LOCK.acquire(blocking=False):
        raise TicketError("Hay otro ticket en curso. Esperá para imprimir.")
    try:
        (printer or printer_for(config)).send("Mostral Caja " + shift["shift_id"], encode_lines(lines, config))
    finally:
        _PRINT_LOCK.release()
