"""Validación del archivo de catálogo y almacenamiento de la copia vigente."""

import base64
import binascii
import hashlib
import json
import re
import sqlite3
import struct
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


SCHEMA_VERSION = 1
DATABASE_VERSION = 2
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 96 * 1024
LABEL_FIELDS = ("name", "sale_unit", "price_ars", "plu")
SALE_UNITS = {
    "100 gr": "100 g", "kg": "kg", "caja": "caja", "pack": "pack",
    "paquete": "paquete", "bolsa": "bolsa", "unidad": "unidad", "metro": "metro",
}


class CatalogError(ValueError):
    """El archivo no se puede aplicar a este puesto."""


@dataclass(frozen=True)
class Revision:
    profile: str
    revision: str
    generated_at: str
    count: int


class Catalog:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            existing = version != 0
            if version == 0:
                db.executescript("""
                    BEGIN;
                    CREATE TABLE IF NOT EXISTS revision (
                        slot INTEGER PRIMARY KEY CHECK (slot = 1),
                        profile TEXT NOT NULL,
                        revision TEXT NOT NULL,
                        generated_at TEXT NOT NULL,
                        count INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS product (
                        id INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        presentation TEXT NOT NULL,
                        sale_unit TEXT NOT NULL,
                        price_ars INTEGER,
                        barcode TEXT NOT NULL,
                        plu INTEGER UNIQUE,
                        active INTEGER NOT NULL,
                        search_text TEXT NOT NULL,
                        thumbnail BLOB
                    );
                    PRAGMA user_version = 1;
                    COMMIT;
                """)
                version = 1
            if version == 1:
                if existing:
                    previous = path.with_name(f"{path.stem}-antes-etiquetas{path.suffix}")
                    if not previous.exists():
                        try:
                            self.backup(previous)
                        except FileExistsError:
                            pass
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS label_queue (
                        product_id INTEGER PRIMARY KEY,
                        reason TEXT NOT NULL,
                        previous_price_ars INTEGER,
                        copies INTEGER NOT NULL DEFAULT 1 CHECK (copies BETWEEN 0 AND 999)
                    );
                    PRAGMA user_version = 2;
                    COMMIT;
                """)
            elif version != DATABASE_VERSION:
                raise CatalogError("La base se abrió con una versión más nueva de Mostral.")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def revision(self) -> Revision | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT profile, revision, generated_at, count FROM revision").fetchone()
        return Revision(**dict(row)) if row else None

    def import_file(
        self, path: Path, *, expected_profile: str | None = None, expected_revision: str | None = None,
    ) -> bool:
        revision, rows = read_snapshot(path)
        if expected_profile is not None and revision.profile != expected_profile:
            raise CatalogError("La instantánea recibida corresponde a otro perfil.")
        if expected_revision is not None and revision.revision != expected_revision:
            raise CatalogError("El ETag no corresponde a la revisión de la instantánea.")
        with closing(self.connect()) as db, db:
            # Keep concurrent readers on the old snapshot until the final commit.
            db.execute("PRAGMA cache_spill = OFF")
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM revision").fetchone()
            if current:
                if current["profile"] != revision.profile:
                    raise CatalogError(f"El puesto usa el perfil «{current['profile']}».")
                is_newer = datetime.fromisoformat(revision.generated_at) > datetime.fromisoformat(current["generated_at"])
                if current["revision"] == revision.revision:
                    if is_newer:
                        db.execute("UPDATE revision SET generated_at = ?", (revision.generated_at,))
                    return False
                if not is_newer:
                    raise CatalogError("El archivo es anterior o tiene la misma fecha que el catálogo vigente.")
            previous = self._label_products(db) if current else {}
            db.execute("DELETE FROM product")
            db.executemany(
                "INSERT INTO product VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows,
            )
            if current:
                self._queue_label_changes(db, previous)
            db.execute("""
                INSERT INTO revision VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(slot) DO UPDATE SET profile = excluded.profile,
                    revision = excluded.revision, generated_at = excluded.generated_at,
                    count = excluded.count
            """, (revision.profile, revision.revision, revision.generated_at, revision.count))
        return True

    @staticmethod
    def _label_products(db):
        return {row["id"]: row for row in db.execute("""
            SELECT id, name, sale_unit, price_ars, plu FROM product WHERE active = 1
        """)}

    def _queue_label_changes(self, db, previous):
        current = self._label_products(db)
        db.executemany("DELETE FROM label_queue WHERE product_id = ?", ((key,) for key in previous.keys() - current.keys()))
        for key, row in current.items():
            old = previous.get(key)
            if old is None:
                reason = "Alta o reactivación"
            elif any(old[field] != row[field] for field in LABEL_FIELDS):
                reason = "Cambio"
            else:
                continue
            db.execute("""
                INSERT INTO label_queue (product_id, reason, previous_price_ars) VALUES (?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET reason =
                    CASE WHEN label_queue.reason = 'Manual' THEN excluded.reason ELSE label_queue.reason END,
                    previous_price_ars = CASE WHEN label_queue.reason = 'Manual'
                        THEN excluded.previous_price_ars ELSE label_queue.previous_price_ars END
            """, (key, reason, old["price_ars"] if old else None))

    def add_label(self, product_id: int) -> None:
        with closing(self.connect()) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO label_queue (product_id, reason)
                SELECT id, 'Manual' FROM product WHERE id = ? AND active = 1
            """, (product_id,))

    def selected_label_ids(self) -> set[int]:
        with closing(self.connect()) as db:
            return {row[0] for row in db.execute("SELECT product_id FROM label_queue WHERE copies > 0")}

    def set_labels_selected(self, product_ids, selected: bool) -> None:
        ids = ((product_id,) for product_id in product_ids)
        with closing(self.connect()) as db, db:
            if selected:
                db.executemany("""
                    INSERT INTO label_queue (product_id, reason)
                    SELECT id, 'Manual' FROM product WHERE id = ? AND active = 1 AND price_ars IS NOT NULL
                    ON CONFLICT(product_id) DO UPDATE SET copies = 1 WHERE label_queue.copies = 0
                """, ids)
            else:
                db.executemany("UPDATE label_queue SET copies = 0 WHERE product_id = ? AND copies > 0", ids)

    def labels(self):
        with closing(self.connect()) as db:
            return db.execute("""
                SELECT p.id, p.name, p.presentation, p.sale_unit, p.price_ars, p.plu,
                    q.reason, q.previous_price_ars, q.copies, r.revision, r.profile
                FROM label_queue q JOIN product p ON p.id = q.product_id CROSS JOIN revision r
                WHERE p.active = 1 ORDER BY p.search_text, p.id
            """).fetchall()

    def set_label_copies(self, product_id: int, copies: int) -> None:
        if type(copies) is not int or not 0 <= copies <= 999:
            raise CatalogError("Ingresá una cantidad entre 0 y 999.")
        with closing(self.connect()) as db, db:
            updated = db.execute("UPDATE label_queue SET copies = ? WHERE product_id = ?", (copies, product_id))
            if copies and not updated.rowcount:
                added = db.execute("""
                    INSERT INTO label_queue (product_id, reason, copies)
                    SELECT id, 'Manual', ? FROM product WHERE id = ? AND active = 1 AND price_ars IS NOT NULL
                """, (copies, product_id))
                if not added.rowcount:
                    raise CatalogError("El producto debe estar activo y tener precio para agregarlo al lote.")

    def search(self, query: str):
        words = normalize(query).split()
        conditions = ["instr(search_text, ?) > 0"] * len(words)
        if words:
            where = "(" + " AND ".join(conditions) + ") OR barcode = ? OR plu = ?"
        else:
            where = "active = 1"
        query = query.strip()
        plu = int(query) if re.fullmatch(r"[0-9]{1,6}", query) else -1
        with closing(self.connect()) as db:
            return db.execute(f"""
                SELECT id, name, presentation, sale_unit, price_ars, barcode, plu, active
                FROM product WHERE {where}
                ORDER BY (coalesce(plu, -1) = ? OR (barcode <> '' AND barcode = ?)) DESC,
                    active DESC, search_text, id
            """, (*words, query, plu, plu, query) if words else (plu, query)).fetchall()

    def thumbnail(self, product_id: int) -> bytes | None:
        return self.thumbnails([product_id]).get(product_id)

    def thumbnails(self, product_ids: list[int]) -> dict[int, bytes]:
        if not product_ids:
            return {}
        slots = ", ".join("?" for _ in product_ids)
        with closing(self.connect()) as db:
            return dict(db.execute(
                f"SELECT id, thumbnail FROM product WHERE id IN ({slots}) AND thumbnail IS NOT NULL",
                product_ids,
            ).fetchall())

    def backup(self, path: Path, *, verify: bool = False) -> None:
        if self.path.resolve() == path.resolve():
            raise CatalogError("Elegí otro archivo para el respaldo.")
        # Exclusivity avoids overwriting an existing backup or a different SQLite file.
        with path.open("xb"):
            pass
        try:
            with closing(self.connect()) as source, closing(sqlite3.connect(path)) as target:
                if verify:
                    source.execute("BEGIN")
                    revision = source.execute("SELECT * FROM revision").fetchall()
                    queue = source.execute("SELECT * FROM label_queue ORDER BY product_id").fetchall()
                source.backup(target)
                if verify and (
                    target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or target.execute("SELECT * FROM revision").fetchall() != [tuple(row) for row in revision]
                    or target.execute("SELECT * FROM label_queue ORDER BY product_id").fetchall()
                    != [tuple(row) for row in queue]
                ):
                    raise CatalogError("El respaldo no conservó la revisión y la cola de etiquetas.")
        except (OSError, sqlite3.Error, CatalogError):
            path.unlink(missing_ok=True)
            raise


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def format_price(price: int | None) -> str:
    return "Precio pendiente" if price is None else f"${price:,}".replace(",", ".")


def make_snapshot(profile: str, generated_at: str, products: list[dict]) -> dict:
    """Construir el archivo a partir de fichas preparadas por el exportador."""
    products = sorted(products, key=lambda product: product["id"])
    payload = {"schema_version": SCHEMA_VERSION, "profile": profile, "products": products}
    checksum = hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()
    return {**payload, "generated_at": generated_at, "count": len(products), "revision": checksum}


def read_snapshot(path: Path) -> tuple[Revision, list[tuple]]:
    with path.open("rb") as file:
        raw = file.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise CatalogError("El archivo supera los 32 MB.")
    try:
        snapshot = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CatalogError("El archivo no contiene un catálogo JSON válido.") from exc
    if (
        not isinstance(snapshot, dict)
        or type(snapshot.get("schema_version")) is not int
        or snapshot["schema_version"] != SCHEMA_VERSION
    ):
        raise CatalogError("La versión de formato del catálogo es incompatible.")
    profile = snapshot.get("profile")
    if not isinstance(profile, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", profile):
        raise CatalogError("El archivo no identifica un perfil de catálogo válido.")
    generated_at = snapshot.get("generated_at")
    try:
        date = datetime.fromisoformat(generated_at)
        if date.utcoffset() is None:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise CatalogError("El catálogo debe incluir fecha y zona horaria.") from exc
    products = snapshot.get("products")
    count = snapshot.get("count")
    if not isinstance(products, list) or not products or type(count) is not int or count != len(products):
        raise CatalogError("El catálogo está vacío o el recuento de fichas no coincide.")

    ids, plus, rows = set(), set(), []
    for product in products:
        row = _product_row(product)
        product_id, plu = row[0], row[6]
        if product_id in ids or (plu is not None and plu in plus):
            raise CatalogError(f"Hay un ID de ficha o PLU repetido cerca de la ficha {product_id}.")
        ids.add(product_id)
        if plu is not None:
            plus.add(plu)
        rows.append(row)
    try:
        expected = make_snapshot(profile, generated_at, products)["revision"]
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CatalogError("El archivo contiene caracteres o valores inválidos.") from exc
    if snapshot.get("revision") != expected:
        raise CatalogError("La huella del catálogo no coincide. Pedí una copia completa del archivo.")
    return Revision(profile, expected, generated_at, count), rows


def _product_row(product) -> tuple:
    if not isinstance(product, dict):
        raise CatalogError("El archivo incluye una ficha de formato inválido.")
    product_id = product.get("id")
    if type(product_id) is not int or not 1 <= product_id <= 2**63 - 1:
        raise CatalogError("Hay una ficha sin un ID válido.")
    try:
        name, presentation, barcode = (product[key] for key in ("name", "presentation", "barcode"))
        unit, price, plu = (product[key] for key in ("sale_unit", "price_ars", "plu"))
        active, category_active = (product[key] for key in ("active", "category_active"))
        if not all(isinstance(field, str) for field in (name, presentation, barcode, unit)):
            raise ValueError
        if not name.strip() or len(name) > 180 or len(presentation) > 4000 or len(barcode) > 100:
            raise ValueError
        if unit not in SALE_UNITS or type(active) is not bool or type(category_active) is not bool:
            raise ValueError
        if price is not None and (type(price) is not int or not 1 <= price <= 999_999_999_999):
            raise ValueError
        if plu is not None and (type(plu) is not int or not 1 <= plu <= 999999):
            raise ValueError
        thumbnail = _thumbnail(product.get("thumbnail_png"))
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise CatalogError(f"La ficha {product_id} tiene campos o miniatura inválidos.") from exc
    return (
        product_id, name, presentation, unit, price, barcode, plu,
        active and category_active, normalize(f"{name} {presentation} {barcode}"), thumbnail,
    )


def _thumbnail(data: str | None) -> bytes | None:
    if data is None:
        return None
    if not isinstance(data, str) or len(data) > 4 * ((MAX_THUMBNAIL_BYTES + 2) // 3):
        raise ValueError
    png = base64.b64decode(data, validate=True)
    if not 33 <= len(png) <= MAX_THUMBNAIL_BYTES or not png.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        raise ValueError
    width, height = struct.unpack_from(">II", png, 16)
    if not (1 <= width <= 320 and 1 <= height <= 320):
        raise ValueError
    return png
