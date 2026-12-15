"""Operaciones del carrito y datos de catálogo fijados al agregar."""

import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal


PESO = Decimal("1")
MAX_UNITS = 999_999_999
WEIGHT_BASE_GRAMS = {"100 gr": 100, "kg": 1000}


def whole(amount: Decimal) -> Decimal:
    """Redondea al peso más cercano; los centavos no se usan en el mostrador."""
    return Decimal(amount).quantize(PESO, rounding=ROUND_HALF_UP)


def money(amount: Decimal) -> str:
    """Importe en pesos enteros con punto de miles: $1.235."""
    value = whole(amount)
    return ("-" if value < 0 else "") + f"${abs(value):,.0f}".replace(",", ".")


def plain_amount(text: str) -> str:
    """Quita los puntos de miles de '1.234' o '1.234,50'; cualquier otro texto queda igual."""
    text = text.strip()
    if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]{1,2})?", text):
        return text.replace(".", "")
    return text


class CartError(ValueError):
    """Una operación sobre el carrito no es válida."""


@dataclass(frozen=True)
class ProductSnapshot:
    id: int
    name: str
    presentation: str
    internal_code: str
    catalog_revision: str
    sale_mode: str


@dataclass(frozen=True)
class CartLine:
    product: ProductSnapshot | None
    category_id: int
    category_name: str
    description: str
    reference_price: Decimal
    price_base: str | None
    quantity: int = 1
    net_grams: int | None = None

    @property
    def amount(self) -> Decimal:
        if self.net_grams is None:
            amount = self.reference_price * self.quantity
        else:
            # Las pesadas se cobran al peso más cercano; ARCA acepta ese redondeo.
            amount = self.reference_price * self.net_grams / WEIGHT_BASE_GRAMS[self.price_base]
        return whole(amount)


def lines_total(lines: tuple[CartLine, ...]) -> Decimal:
    return sum((line.amount for line in lines), Decimal("0.00"))


def product_line(row) -> CartLine:
    if row is None:
        raise CartError("El producto ya no está en el catálogo.")
    if not row["active"]:
        raise CartError("El producto o su rubro está inactivo.")
    if row["price_ars"] is None or row["price_ars"] <= 0:
        raise CartError("El producto requiere un precio positivo en el catálogo.")
    if not row["sale_mode"] or not row["catalog_revision"]:
        raise CartError("Actualizá al catálogo de venta para agregar esta ficha.")
    if row["sale_mode"] == "weight" and row["sale_unit"] not in WEIGHT_BASE_GRAMS:
        raise CartError("La ficha por peso requiere un precio por kg o por 100 g.")
    product = ProductSnapshot(
        row["id"], row["name"], row["presentation"], row["internal_code"],
        row["catalog_revision"], row["sale_mode"],
    )
    return CartLine(
        product, row["category_id"], row["category_name"], product.name,
        Decimal(row["price_ars"]), row["sale_unit"],
    )


class Cart:
    def __init__(self):
        self.lines: tuple[CartLine, ...] = ()
        self.history: list[tuple[CartLine, ...]] = []

    @property
    def total(self) -> Decimal:
        return lines_total(self.lines)

    def add_product(self, row) -> int:
        line = product_line(row)
        if line.product.sale_mode == "weight":
            raise CartError("Este producto se vende por peso y requiere una pesada.")
        for index, current in enumerate(self.lines):
            if line == replace(current, quantity=1):
                self.set_quantity(index, current.quantity + 1)
                return index
        return self._append(line)

    def add_weight(self, line: CartLine, net_grams: int) -> int:
        if line.product is None or line.product.sale_mode != "weight":
            raise CartError("La ficha debe venderse por peso.")
        if type(net_grams) is not int or net_grams <= 0:
            raise CartError("El peso neto debe ser mayor que cero.")
        weighed = replace(line, net_grams=net_grams)
        if weighed.amount <= 0:
            raise CartError("La pesada no llega a $1.")
        return self._append(weighed)

    def add_open(self, category_id: int, category_name: str, amount_text: str, description: str) -> int:
        if category_id <= 0 or not category_name.strip():
            raise CartError("Elegí un rubro activo para la venta rápida.")
        amount_text = plain_amount(amount_text)
        if not re.fullmatch(r"[0-9]{1,16}(?:[,.][0-9]{1,2})?", amount_text):
            raise CartError("Ingresá un importe positivo, por ejemplo 1.500.")
        amount = Decimal(amount_text.replace(",", "."))
        if whole(amount) <= 0:
            raise CartError("Ingresá un importe mayor que cero.")
        description = description.strip()
        if len(description) > 200:
            raise CartError("La descripción admite hasta 200 caracteres.")
        return self._append(CartLine(None, category_id, category_name, description, whole(amount), None))

    def set_quantity(self, index: int, quantity: int) -> None:
        line = self.lines[index]
        if line.product is None:
            raise CartError("La venta rápida se carga por importe.")
        if line.net_grams is not None:
            raise CartError("Para corregir el peso, quitá el renglón y volvé a pesar.")
        if type(quantity) is not int or not 1 <= quantity <= MAX_UNITS:
            raise CartError(f"Ingresá una cantidad entera entre 1 y {MAX_UNITS}.")
        if quantity != line.quantity:
            self._save(self.lines[:index] + (replace(line, quantity=quantity),) + self.lines[index + 1:])

    def remove(self, index: int) -> None:
        self._save(self.lines[:index] + self.lines[index + 1:])

    def undo(self) -> None:
        if self.history:
            self._set_lines(self.history[-1])
            self.history.pop()

    def _append(self, line: CartLine) -> int:
        index = len(self.lines)
        self._save(self.lines + (line,))
        return index

    def _save(self, lines: tuple[CartLine, ...]) -> None:
        previous = self.lines
        self._set_lines(lines)
        self.history.append(previous)

    def _set_lines(self, lines: tuple[CartLine, ...]) -> None:
        self.lines = lines
