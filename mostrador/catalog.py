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
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


LEGACY_SCHEMA = 1
SALES_SCHEMA = 2
SALES_PROFILE = "venta"
LEGACY_PROFILE = "aura-local"
TEST_PROFILE = "aura-dulce-y-salado"
DATABASE_VERSION = 5
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 96 * 1024
LABEL_FIELDS = ("name", "sale_unit", "price_ars", "plu")
DISPLAY_PLU = "coalesce(p.plu, (SELECT min(code) FROM legacy_plu WHERE product_id = p.id))"
PRODUCT_DETAILS = f"""
    SELECT p.id, p.name, p.presentation, p.sale_unit, p.price_ars, p.barcode,
        {DISPLAY_PLU} AS plu, p.active,
        (SELECT group_concat(code, ', ') FROM (
            SELECT code FROM legacy_plu WHERE product_id = p.id ORDER BY code
        )) AS legacy_plu_codes,
        s.internal_code, s.sale_mode, s.is_web_visible, s.product_active, s.category_active,
        s.category_id, s.category_name, r.revision AS catalog_revision,
        (s.product_id IS NOT NULL AND p.active = 1 AND coalesce(p.price_ars, 0) > 0) AS sale_eligible
"""
PRODUCT_TABLES = """
    FROM product p LEFT JOIN sales_product s ON s.product_id = p.id
    LEFT JOIN revision r ON r.slot = 1
"""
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
    schema_version: int = LEGACY_SCHEMA

    @property
    def is_sales(self) -> bool:
        return self.schema_version == SALES_SCHEMA


@dataclass
class Snapshot:
    revision: Revision
    products: list[tuple]
    sales: list[tuple]
    legacy_plu: list[tuple]


class CatalogReduction(CatalogError):
    def __init__(self, current, incoming, missing):
        self.approval = (current.revision, incoming.revision)
        self.missing = missing
        super().__init__(f"Faltan {len(missing)} productos. Revisá la baja antes de actualizar.")


def _check_reduction(db, current, snapshot, approval):
    active = {row[0]: row[4] for row in snapshot.products if row[7]}
    if not active:
        raise CatalogError("El catálogo no tiene productos activos.")
    if not current:
        return
    old = db.execute("SELECT id, name, presentation, price_ars FROM product WHERE active ORDER BY name, id").fetchall()
    missing = []
    for key, name, presentation, price in old:
        if key not in active:
            reason = "ausente o inactivo"
        elif price is not None and active[key] is None:
            reason = "sin precio"
        else:
            continue
        missing.append(f"#{key} · {name} {presentation} · {reason}")

    def abnormal(before, after):
        loss = before - after
        return loss * 2 > before or (loss >= 10 and loss * 5 > before)

    priced_before = sum(row[3] is not None for row in old)
    priced_after = sum(price is not None for price in active.values())
    if abnormal(len(old), len(active)) or abnormal(priced_before, priced_after):
        change = CatalogReduction(current, snapshot.revision, missing)
        if approval != change.approval:
            raise change


class Catalog:
    def __init__(self, path: Path, *, label_station: bool = True):
        self.path = path
        self.label_station = label_station
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= DATABASE_VERSION:
                raise CatalogError("La base se abrió con una versión más nueva de Mostral.")
            if version == 0:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS revision (
                        slot INTEGER PRIMARY KEY CHECK (slot = 1),
                        profile TEXT NOT NULL,
                        revision TEXT NOT NULL,
                        generated_at TEXT NOT NULL,
                        count INTEGER NOT NULL
                    )
                """)
                db.execute("""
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
                    )
                """)
            if version < 2:
                if version == 1:
                    self._migration_backup("antes-etiquetas")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS label_queue (
                        product_id INTEGER PRIMARY KEY,
                        reason TEXT NOT NULL,
                        previous_price_ars INTEGER,
                        copies INTEGER NOT NULL DEFAULT 1 CHECK (copies BETWEEN 0 AND 999)
                    )
                """)
            if version < 3:
                if version == 2:
                    self._migration_backup("antes-catalogo-venta", verify=True)
                db.execute("ALTER TABLE revision ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1")
                db.execute("""
                    CREATE TABLE sales_product (
                        product_id INTEGER PRIMARY KEY,
                        internal_code TEXT NOT NULL,
                        sale_mode TEXT NOT NULL,
                        is_web_visible INTEGER NOT NULL,
                        product_active INTEGER NOT NULL,
                        category_active INTEGER NOT NULL,
                        category_id INTEGER NOT NULL,
                        category_name TEXT NOT NULL
                    )
                """)
                db.execute("""
                    CREATE TABLE legacy_plu (
                        product_id INTEGER NOT NULL,
                        code INTEGER NOT NULL,
                        PRIMARY KEY (product_id, code)
                    )
                """)
            if version < 4:
                db.execute("""
                    CREATE TABLE cart_favorite (
                        slot INTEGER PRIMARY KEY CHECK (slot BETWEEN 5 AND 8),
                        product_id INTEGER NOT NULL
                    )
                """)
            if version < 5:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS catalog_application (
                        slot INTEGER PRIMARY KEY CHECK (slot = 1), applied_at TEXT NOT NULL
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS label_dispatch (
                        product_id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL
                    )
                """)
                current = self._read_revision(db, DATABASE_VERSION)
                self._record_application(db, current, previous=None)
                db.execute(f"PRAGMA user_version = {DATABASE_VERSION}")

    def _migration_backup(self, suffix: str, *, verify: bool = False) -> None:
        path = self.path.with_name(f"{self.path.stem}-{suffix}{self.path.suffix}")
        if not path.exists():
            with TemporaryDirectory(prefix="mostral-respaldo-", dir=path.parent) as directory:
                staged = Path(directory) / path.name
                self.backup(staged, verify=verify)
                staged.rename(path)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def revision(self) -> Revision | None:
        with closing(self.connect()) as db:
            return self._read_revision(db, DATABASE_VERSION)

    def _labels_enabled(self, db) -> bool:
        if self.label_station:
            return True
        revision = self._read_revision(db, DATABASE_VERSION)
        return revision is not None and not revision.is_sales

    def labels_enabled(self) -> bool:
        with closing(self.connect()) as db:
            return self._labels_enabled(db)

    def applied_status(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("""
                SELECT r.revision, a.applied_at FROM revision r JOIN catalog_application a USING (slot)
                WHERE r.schema_version = ?
            """, (SALES_SCHEMA,)).fetchone()
            pending = db.execute("""
                SELECT coalesce(sum(q.copies), 0) FROM label_queue q JOIN product p ON p.id = q.product_id
                WHERE q.copies > 0 AND p.active = 1
            """).fetchone()[0] if self._labels_enabled(db) else 0
            return (*row, pending) if row else (None, None, pending)

    @staticmethod
    def _record_application(db, revision, *, previous):
        if revision is None or not revision.is_sales:
            db.execute("DELETE FROM catalog_application")
        elif previous is None or previous.revision != revision.revision:
            db.execute("INSERT OR REPLACE INTO catalog_application VALUES (1, ?)",
                       (datetime.now(timezone.utc).isoformat(),))

    @staticmethod
    def _read_revision(db, version: int) -> Revision | None:
        schema = "schema_version" if version >= 3 else "1 AS schema_version"
        row = db.execute(f"SELECT profile, revision, generated_at, count, {schema} FROM revision").fetchone()
        return Revision(*row) if row else None

    def import_file(
        self, path: Path, *, expected_schema: int | None = None, expected_revision: str | None = None,
        test_backup: Path | None = None, approval: tuple[str, str] | None = None,
    ) -> bool:
        snapshot = read_snapshot(path)
        revision = snapshot.revision
        if expected_schema is not None and revision.schema_version != expected_schema:
            raise CatalogError("La instantánea recibida corresponde a otra versión de catálogo.")
        if expected_revision is not None and revision.revision != expected_revision:
            raise CatalogError("El ETag no corresponde a la revisión de la instantánea.")
        with closing(self.connect()) as db, db:
            # Keep concurrent readers on the old snapshot until the final commit.
            db.execute("PRAGMA cache_spill = OFF")
            db.execute("BEGIN IMMEDIATE")
            current = self._read_revision(db, DATABASE_VERSION)
            if test_backup is not None:
                if current is None or current.is_sales or current.profile != TEST_PROFILE or not revision.is_sales:
                    raise CatalogError(f"El cambio de perfil requiere una base {TEST_PROFILE} y un catálogo de venta.")
                self.backup(test_backup, verify=True)
                db.execute("DELETE FROM label_queue")
                db.execute("DELETE FROM label_dispatch")
            elif current:
                if revision.is_sales and not current.is_sales and current.profile == LEGACY_PROFILE:
                    self._migration_backup("antes-catalogo-venta", verify=True)
                else:
                    if not self._same_catalog(current, revision):
                        raise CatalogError(f"El puesto usa el catálogo «{current.profile}» v{current.schema_version}.")
                    is_newer = datetime.fromisoformat(revision.generated_at) > datetime.fromisoformat(current.generated_at)
                    if current.revision == revision.revision:
                        if is_newer:
                            db.execute("UPDATE revision SET generated_at = ?", (revision.generated_at,))
                        return False
                    if not is_newer:
                        raise CatalogError("El archivo es anterior o tiene la misma fecha que el catálogo vigente.")
            _check_reduction(db, None if test_backup else current, snapshot, approval)
            previous = self._label_products(db) if current and test_backup is None else None
            self._replace_catalog(db, snapshot)
            self._record_application(db, revision, previous=current)
            if previous is not None and self._labels_enabled(db):
                self._queue_label_changes(db, previous, keep_inactive=revision.is_sales)
        return True

    @staticmethod
    def _same_catalog(first: Revision, second: Revision) -> bool:
        return (first.schema_version, first.profile) == (second.schema_version, second.profile)

    @staticmethod
    def _replace_catalog(db, snapshot: Snapshot) -> None:
        db.execute("DELETE FROM legacy_plu")
        db.execute("DELETE FROM sales_product")
        db.execute("DELETE FROM product")
        db.executemany("INSERT INTO product VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", snapshot.products)
        db.executemany("INSERT INTO sales_product VALUES (?, ?, ?, ?, ?, ?, ?, ?)", snapshot.sales)
        db.executemany("INSERT INTO legacy_plu VALUES (?, ?)", snapshot.legacy_plu)
        revision = snapshot.revision
        db.execute("""
            INSERT INTO revision VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(slot) DO UPDATE SET profile = excluded.profile, revision = excluded.revision,
                generated_at = excluded.generated_at, count = excluded.count, schema_version = excluded.schema_version
        """, (revision.profile, revision.revision, revision.generated_at, revision.count, revision.schema_version))

    def restore_catalog(self, path: Path) -> None:
        """Recover the catalog tables while keeping the live operational tables."""
        if path.resolve() == self.path.resolve():
            raise CatalogError("Elegí un respaldo distinto del catálogo abierto.")
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as source:
            source.execute("BEGIN")
            version = source.execute("PRAGMA user_version").fetchone()[0]
            if not 1 <= version <= DATABASE_VERSION or source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise CatalogError("El archivo no es un respaldo válido de Mostral.")
            revision = self._read_revision(source, version)
            products = source.execute("SELECT * FROM product").fetchall()
            sales = source.execute("SELECT * FROM sales_product").fetchall() if version >= 3 else []
            aliases = source.execute("SELECT * FROM legacy_plu").fetchall() if version >= 3 else []
            if revision is None or not products or revision.count != len(products):
                raise CatalogError("El respaldo no contiene una revisión completa.")
            if revision.is_sales:
                if revision.profile != SALES_PROFILE or {row[0] for row in sales} != {row[0] for row in products}:
                    raise CatalogError("El respaldo contiene una revisión de venta incompleta.")
            elif revision.schema_version != LEGACY_SCHEMA or sales or aliases:
                raise CatalogError("El respaldo contiene una revisión incompatible.")
            _snapshot_date(revision.generated_at)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA cache_spill = OFF")
            db.execute("BEGIN IMMEDIATE")
            current = self._read_revision(db, DATABASE_VERSION)
            if current and not self._same_catalog(current, revision):
                legacy = revision if current.is_sales else current
                if current.is_sales == revision.is_sales or legacy.profile != LEGACY_PROFILE:
                    raise CatalogError("El respaldo corresponde a otro catálogo.")
            previous = self._label_products(db) if current and revision.is_sales and self.label_station else None
            self._replace_catalog(db, Snapshot(revision, products, sales, aliases))
            self._record_application(db, revision, previous=current)
            if previous is not None:
                self._queue_label_changes(db, previous, keep_inactive=True)

    @staticmethod
    def _label_products(db):
        return {row["id"]: row for row in db.execute(f"""
            SELECT id, name, sale_unit, price_ars, {DISPLAY_PLU} AS plu FROM product p WHERE active = 1
        """)}

    def _queue_label_changes(self, db, previous, *, keep_inactive: bool):
        current = self._label_products(db)
        if not keep_inactive:
            removed = [(key,) for key in previous.keys() - current.keys()]
            db.executemany("DELETE FROM label_queue WHERE product_id = ?", removed)
            db.executemany("DELETE FROM label_dispatch WHERE product_id = ?", removed)
        for key, row in current.items():
            old = previous.get(key)
            if old is None:
                reason = "Alta o reactivación"
            elif any(old[field] != row[field] for field in LABEL_FIELDS):
                reason = "Cambio"
            else:
                continue
            db.execute("DELETE FROM label_dispatch WHERE product_id = ?", (key,))
            db.execute("""
                INSERT INTO label_queue (product_id, reason, previous_price_ars) VALUES (?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET reason =
                    CASE WHEN label_queue.reason = 'Manual' THEN excluded.reason ELSE label_queue.reason END,
                    previous_price_ars = CASE WHEN label_queue.reason = 'Manual'
                        THEN excluded.previous_price_ars ELSE label_queue.previous_price_ars END,
                    copies = CASE WHEN ? AND label_queue.copies = 0 THEN 1 ELSE label_queue.copies END
            """, (key, reason, old["price_ars"] if old else None, keep_inactive))

    def add_label(self, product_id: int) -> None:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_label_station(db)
            db.execute("""
                INSERT OR IGNORE INTO label_queue (product_id, reason)
                SELECT id, 'Manual' FROM product WHERE id = ? AND active = 1
            """, (product_id,))

    def selected_label_ids(self) -> set[int]:
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            if not self._labels_enabled(db):
                return set()
            return {row[0] for row in db.execute("""
                SELECT q.product_id FROM label_queue q JOIN product p ON p.id = q.product_id
                WHERE q.copies > 0 AND p.active = 1
            """)}

    def set_labels_selected(self, product_ids, selected: bool) -> None:
        ids = ((product_id,) for product_id in product_ids)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_label_station(db)
            if selected:
                db.executemany("""
                    INSERT INTO label_queue (product_id, reason)
                    SELECT id, 'Manual' FROM product WHERE id = ? AND active = 1 AND price_ars IS NOT NULL
                    ON CONFLICT(product_id) DO UPDATE SET copies = 1 WHERE label_queue.copies = 0
                """, ids)
            else:
                db.executemany("""
                    UPDATE label_queue SET copies = 0 WHERE product_id = ? AND copies > 0
                    AND product_id NOT IN (SELECT product_id FROM label_dispatch)
                """, ids)

    def labels(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            return self._labels(db) if self._labels_enabled(db) else []

    @staticmethod
    def _labels(db):
        return db.execute(f"""
            SELECT p.id, p.name, p.presentation, p.sale_unit, p.price_ars, {DISPLAY_PLU} AS plu,
                q.reason, q.previous_price_ars, q.copies, r.revision, r.profile, d.batch_id
            FROM label_queue q JOIN product p ON p.id = q.product_id CROSS JOIN revision r
                LEFT JOIN label_dispatch d ON d.product_id = p.id
            WHERE p.active = 1 ORDER BY p.search_text, p.id
        """).fetchall()

    def _check_label_station(self, db):
        if not self._labels_enabled(db):
            raise CatalogError("Prepará las etiquetas en el puesto de góndola del local.")

    def claim_labels(self, rows):
        batch_id = str(uuid4())
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_label_station(db)
            available = tuple(row for row in self._labels(db) if row["copies"] > 0 and row["batch_id"] is None)
            if not rows or rows != available:
                raise CatalogError("El lote cambió. Revisalo antes de imprimir.")
            db.executemany("INSERT INTO label_dispatch VALUES (?, ?)", ((row["id"], batch_id) for row in rows))
        return batch_id

    def finish_labels(self, batch_id):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM label_queue WHERE product_id IN (SELECT product_id FROM label_dispatch WHERE batch_id = ?)",
                       (batch_id,))
            db.execute("DELETE FROM label_dispatch WHERE batch_id = ?", (batch_id,))

    def record_label_printed(self, batch_id, product_id):
        """Descuenta una copia confirmada para que un corte posterior conserve sólo las faltantes."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM label_dispatch WHERE product_id = ? AND batch_id = ?",
                              (product_id, batch_id)).fetchone():
                return
            db.execute("UPDATE label_queue SET copies = copies - 1 WHERE product_id = ? AND copies > 0", (product_id,))
            left = db.execute("SELECT copies FROM label_queue WHERE product_id = ?", (product_id,)).fetchone()
            if left is None or left[0] == 0:
                db.execute("DELETE FROM label_queue WHERE product_id = ?", (product_id,))
                db.execute("DELETE FROM label_dispatch WHERE product_id = ? AND batch_id = ?", (product_id, batch_id))

    def release_labels(self, batch_id, product_ids):
        """Devuelve al lote, con sus copias, los productos que no llegaron a enviarse."""
        with closing(self.connect()) as db, db:
            db.executemany("DELETE FROM label_dispatch WHERE product_id = ? AND batch_id = ?",
                           ((product_id, batch_id) for product_id in product_ids))

    def resolve_label(self, product_id, batch_id, *, reprint):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_label_station(db)
            updated = db.execute("DELETE FROM label_dispatch WHERE product_id = ? AND batch_id = ?", (product_id, batch_id))
            if not updated.rowcount:
                raise CatalogError("El envío cambió. Revisá el lote actualizado.")
            if not reprint:
                db.execute("DELETE FROM label_queue WHERE product_id = ?", (product_id,))

    def set_label_copies(self, product_id: int, copies: int) -> None:
        if type(copies) is not int or not 0 <= copies <= 999:
            raise CatalogError("Ingresá una cantidad entre 0 y 999.")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_label_station(db)
            if db.execute("SELECT 1 FROM label_dispatch WHERE product_id = ?", (product_id,)).fetchone():
                raise CatalogError("Revisá el envío anterior antes de cambiar las copias.")
            updated = db.execute("UPDATE label_queue SET copies = ? WHERE product_id = ?", (copies, product_id))
            if copies and not updated.rowcount:
                added = db.execute("""
                    INSERT INTO label_queue (product_id, reason, copies)
                    SELECT id, 'Manual', ? FROM product WHERE id = ? AND active = 1 AND price_ars IS NOT NULL
                """, (copies, product_id))
                if not added.rowcount:
                    raise CatalogError("El producto debe estar activo y tener precio para agregarlo al lote.")

    def search(self, query: str, *, include_internal: bool = False):
        """Busca por nombre, presentación, código de barras o código interno.

        El PLU de la balanza ya no se usa para vender: se conserva en la base sólo como dato histórico.
        """
        words = normalize(query).split()
        query = query.strip()
        exact_barcode = "(p.barcode <> '' AND p.barcode = :query)"
        exact_internal = "s.internal_code = :query COLLATE NOCASE" if include_internal else "0"
        match_rank = f"CASE WHEN {exact_barcode} THEN 3 WHEN {exact_internal} THEN 2 ELSE 0 END"
        params = {"query": query}
        where = "p.active = 1"
        if words:
            params.update({f"word{i}": word for i, word in enumerate(words)})
            name_match = " AND ".join(f"instr(p.search_text, :word{i}) > 0" for i in range(len(words)))
            where = f"({name_match}) OR {exact_barcode} OR {exact_internal}"
        with closing(self.connect()) as db:
            return db.execute(f"""
                {PRODUCT_DETAILS}, {match_rank} AS match_rank {PRODUCT_TABLES}
                WHERE {where}
                ORDER BY match_rank DESC, p.active DESC, p.search_text, p.id
            """, params).fetchall()

    def sale_product(self, product_id: int):
        with closing(self.connect()) as db:
            return db.execute(f"{PRODUCT_DETAILS} {PRODUCT_TABLES} WHERE p.id = ?", (product_id,)).fetchone()

    def sale_categories(self) -> dict[int, str]:
        with closing(self.connect()) as db:
            return dict(db.execute("""
                SELECT DISTINCT category_id, category_name FROM sales_product
                WHERE category_active = 1 ORDER BY category_name COLLATE NOCASE, category_id
            """))

    def cart_favorites(self) -> dict[int, int]:
        with closing(self.connect()) as db:
            return dict(db.execute("SELECT slot, product_id FROM cart_favorite"))

    def set_cart_favorite(self, slot: int, product_id: int | None) -> None:
        with closing(self.connect()) as db, db:
            if product_id is None:
                db.execute("DELETE FROM cart_favorite WHERE slot = ?", (slot,))
            else:
                db.execute("""
                    INSERT INTO cart_favorite VALUES (?, ?)
                    ON CONFLICT(slot) DO UPDATE SET product_id = excluded.product_id
                """, (slot, product_id))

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


def make_snapshot(profile: str | None, generated_at: str, products: list[dict]) -> dict:
    """Construir una revisión v1 con perfil o una revisión v2 sin perfil."""
    products = sorted(products, key=lambda product: product["id"])
    payload = {"schema_version": SALES_SCHEMA if profile is None else LEGACY_SCHEMA, "products": products}
    if profile is not None:
        payload["profile"] = profile
    checksum = hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()
    return {**payload, "generated_at": generated_at, "count": len(products), "revision": checksum}


def read_snapshot(path: Path) -> Snapshot:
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
        or snapshot["schema_version"] not in (LEGACY_SCHEMA, SALES_SCHEMA)
    ):
        raise CatalogError("La versión de formato del catálogo es incompatible.")
    schema = snapshot["schema_version"]
    profile = snapshot.get("profile")
    if schema == LEGACY_SCHEMA:
        if not isinstance(profile, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", profile):
            raise CatalogError("El archivo no identifica un perfil de catálogo válido.")
    elif "profile" in snapshot:
        raise CatalogError("El catálogo de venta v2 debe ser independiente del perfil.")
    generated_at = snapshot.get("generated_at")
    _snapshot_date(generated_at)
    products = snapshot.get("products")
    count = snapshot.get("count")
    if not isinstance(products, list) or not products or type(count) is not int or count != len(products):
        raise CatalogError("El catálogo está vacío o el recuento de fichas no coincide.")

    ids, plus, rows, sales, aliases = set(), set(), [], [], []
    for product in products:
        row = _product_row(product, schema)
        product_id, plu = row[0], row[6]
        if product_id in ids or (plu is not None and plu in plus):
            raise CatalogError(f"Hay un ID de ficha o PLU repetido cerca de la ficha {product_id}.")
        ids.add(product_id)
        if plu is not None:
            plus.add(plu)
        rows.append(row)
        if schema == SALES_SCHEMA:
            details, codes = _sales_fields(product, product_id, row[7])
            sales.append(details)
            aliases.extend((product_id, code) for code in codes)
    try:
        expected = make_snapshot(profile, generated_at, products)["revision"]
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CatalogError("El archivo contiene caracteres o valores inválidos.") from exc
    if snapshot.get("revision") != expected:
        raise CatalogError("La huella del catálogo no coincide. Pedí una copia completa del archivo.")
    return Snapshot(Revision(profile or SALES_PROFILE, expected, generated_at, count, schema), rows, sales, aliases)


def _snapshot_date(value) -> datetime:
    try:
        date = datetime.fromisoformat(value)
        if date.utcoffset() is None:
            raise ValueError
        return date
    except (TypeError, ValueError) as exc:
        raise CatalogError("El catálogo debe incluir fecha y zona horaria.") from exc


def _product_row(product, schema: int) -> tuple:
    if not isinstance(product, dict):
        raise CatalogError("El archivo incluye una ficha de formato inválido.")
    product_id = product.get("id")
    if type(product_id) is not int or not 1 <= product_id <= 2**63 - 1:
        raise CatalogError("Hay una ficha sin un ID válido.")
    try:
        name, presentation, barcode = (product[key] for key in ("name", "presentation", "barcode"))
        unit, price = (product[key] for key in ("sale_unit", "price_ars"))
        plu = product["plu"] if schema == LEGACY_SCHEMA else None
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
        thumbnail = _thumbnail(product["thumbnail_png"] if schema == SALES_SCHEMA else product.get("thumbnail_png"))
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise CatalogError(f"La ficha {product_id} tiene campos o miniatura inválidos.") from exc
    return (
        product_id, name, presentation, unit, price, barcode, plu,
        active and category_active, normalize(f"{name} {presentation} {barcode}"), thumbnail,
    )


def _sales_fields(product: dict, product_id: int, active: bool) -> tuple[tuple, list[int]]:
    try:
        internal_code, sale_mode = product["internal_code"], product["sale_mode"]
        visible, category = product["is_web_visible"], product["category"]
        category_id, category_name = category["id"], category["name"]
        codes = product["legacy_plu_codes"]
        if not isinstance(internal_code, str) or not internal_code.strip() or sale_mode not in ("weight", "unit"):
            raise ValueError
        if type(visible) is not bool or type(category_id) is not int or not 1 <= category_id <= 2**63 - 1:
            raise ValueError
        if not isinstance(category_name, str) or not 1 <= len(category_name) <= 100:
            raise ValueError
        if not isinstance(codes, list) or any(type(code) is not int or not 1 <= code <= 9999 for code in codes):
            raise ValueError
        if codes != sorted(set(codes)) or (codes and not active):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise CatalogError(f"La ficha {product_id} tiene datos de venta inválidos o incompletos.") from exc
    return (
        product_id, internal_code, sale_mode, visible, product["active"], product["category_active"],
        category_id, category_name,
    ), codes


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
