"""Plan de actualización del catálogo comercial para una Kretz Aura."""

import json
import unicodedata
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from mostrador.catalog import Catalog
from mostrador.sync import PROFILE


class AuraError(ValueError):
    pass


@dataclass(frozen=True)
class AuraProduct:
    plu: int
    name: str
    kind: str
    code: str
    amount: int
    tare: str = "0000"
    expiry: str = "000"

    @property
    def cents(self) -> int:
        return self.amount * (10 if self.kind in "AB" else 1)

    def write_command(self, device: int) -> str:
        return (f"H{device:02d}2005{self.plu:06d}{self.name:16}{self.plu:06d}"
                f"{self.kind}{self.amount:06d}{self.tare}{self.expiry}")


@dataclass(frozen=True)
class CommercialProduct:
    id: int
    name: str
    sale_unit: str
    price_ars: int | None
    plu: int | None
    active: bool


@dataclass(frozen=True)
class Link:
    product_id: int
    name: str
    record: AuraProduct


@dataclass(frozen=True)
class Change:
    name: str
    before: AuraProduct | None
    after: AuraProduct | None
    product: CommercialProduct | None

    @property
    def plu(self) -> int:
        return (self.after or self.before).plu

    @property
    def action(self) -> str:
        if self.before is None:
            return "Alta"
        return "Retiro" if self.after is None else "Cambio"

    def command(self, device: int) -> str:
        if self.after is None:
            return f"H{device:02d}3005{self.plu:06d}"
        return self.after.write_command(device)


@dataclass(frozen=True)
class Plan:
    revision: str
    changes: tuple[Change, ...]
    review: tuple[tuple[int | None, str, str], ...]
    links: dict[int, Link]


def catalog_rows(catalog: Catalog) -> tuple[str, list[CommercialProduct]]:
    with closing(catalog.connect()) as db:
        db.execute("BEGIN")
        revision = db.execute("SELECT profile, revision FROM revision").fetchone()
        if revision is None or revision["profile"] != PROFILE:
            raise AuraError("Sincronizá primero el catálogo comercial aura-local.")
        rows = db.execute("SELECT id, name, sale_unit, price_ars, plu, active FROM product ORDER BY id")
        return revision["revision"], [CommercialProduct(**dict(row)) for row in rows]


def read_links(path: Path) -> dict[int, Link] | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        links = {}
        for entry in document:
            record = AuraProduct(**entry["record"])
            links[record.plu] = Link(entry["product_id"], entry["name"], record)
        return links
    except FileNotFoundError:
        return None
    except (TypeError, ValueError, KeyError) as exc:
        raise AuraError(f"No se pudo leer el registro de esta Aura. Revisá {path}.") from exc


def save_links(path: Path, links: dict[int, Link]) -> None:
    # Una relectura interrumpida deja disponible el último registro confirmado.
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump([asdict(link) for link in links.values()], file, ensure_ascii=False)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def display_name(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name.upper())
    ascii_name = normalized.encode("ascii", errors="ignore").decode("ascii")
    return " ".join(ascii_name.split())[:16].rstrip()


def target_record(product: CommercialProduct, current: AuraProduct | None, name: str) -> AuraProduct:
    plu = product.plu
    if not 1 <= plu <= 9999:
        raise AuraError("PLU fuera del rango de la Aura.")
    if product.price_ars is None:
        raise AuraError("Precio minorista pendiente.")
    if product.sale_unit == "metro":
        raise AuraError("La Aura no tiene tipo de cobro por metro.")
    if not name:
        raise AuraError("El nombre necesita caracteres que admita la Aura.")
    amount = product.price_ars * (10 if product.sale_unit == "100 gr" else 1)
    if amount > 99999:
        raise AuraError("El precio supera el límite de la Aura.")
    by_weight = product.sale_unit in ("100 gr", "kg")
    # La lectura de esta Aura desplaza el código comercial; la escritura usa el PLU completo.
    read_code = f"{plu:05d}0"
    if current is not None and current.code != read_code:
        raise AuraError("El código en la balanza no coincide con el PLU comercial.")
    extended = amount >= 10000 or (current is not None and current.kind in "AB")
    kind = ("B" if by_weight else "A") if extended else ("P" if by_weight else "N")
    return AuraProduct(
        plu, name, kind, read_code, amount * (10 if extended else 100),
        current.tare if current else "0000", current.expiry if current else "000",
    )


def make_plan(
    revision: str,
    products: list[CommercialProduct],
    inventory: dict[int, AuraProduct],
    known: dict[int, Link] | None,
) -> Plan:
    links = dict(known or {})
    active_by_plu = {row.plu: row for row in products if row.active and row.plu is not None}
    changes = []
    review = [(None, row.name, "Asigná el PLU en Dulce y Salado si se vende en la Aura.")
              for row in products if row.active and row.plu is None]

    for plu, product in active_by_plu.items():
        current = inventory.get(plu)
        prior = links.get(plu)
        name = display_name(product.name)
        if prior is not None and prior.product_id != product.id and current is not None:
            review.append((plu, product.name, "El PLU grabado corresponde a otra ficha. Revisá la asociación."))
            continue
        if prior is not None and prior.product_id == product.id and prior.name == product.name:
            name = prior.record.name
        elif known is None and current is not None:
            # La primera lectura conserva las abreviaturas grabadas durante el cotejo comercial.
            name = current.name
        try:
            target = target_record(product, current, name)
        except AuraError as exc:
            review.append((plu, product.name, str(exc)))
            continue
        if current != target:
            changes.append(Change(product.name, current, target, product))
            if known is None and current is not None:
                links[plu] = Link(product.id, product.name, current)
        else:
            links[plu] = Link(product.id, product.name, current)

    for plu, record in inventory.items():
        if plu in active_by_plu:
            continue
        prior = links.get(plu)
        if prior is None or prior.record != record:
            review.append((plu, record.name, "PLU sin asociación vigente o con cambios en la Aura. Revisá antes de retirar."))
            continue
        changes.append(Change(prior.name, record, None, None))

    links = {plu: link for plu, link in links.items() if plu in inventory or plu in active_by_plu}
    return Plan(revision, tuple(sorted(changes, key=lambda change: change.plu)), tuple(review), links)


def verified_links(plan: Plan, inventory: dict[int, AuraProduct]) -> tuple[dict[int, Link], list[int]]:
    links = dict(plan.links)
    pending = []
    for change in plan.changes:
        if inventory.get(change.plu) != change.after:
            pending.append(change.plu)
        elif change.after is None:
            links.pop(change.plu, None)
        else:
            links[change.plu] = Link(change.product.id, change.product.name, change.after)
    return links, pending
