"""Borradores del puesto, independientes del catálogo y de las ventas."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from mostrador.branding import OPERATIONS_FILENAME
from mostrador.cart import Cart, CartError, CartLine, ProductSnapshot, lines_total
from mostrador.cash import create_cash_schema
from mostrador.catalog_reporting import create_catalog_report_schema
from mostrador.checkout import create_checkout_schema, create_qr_schema
from mostrador.credit_accounts import migrate_accounts, migrate_credit_recovery
from mostrador.credit_checkout import create_credit_schema
from mostrador.intake import create_intake_schema
from mostrador.sale_billing import create_billing_schema
from mostrador.sale_history import create_correction_schema
from mostrador.sale_sync import migrate_outbox
from mostrador.thermal_ticket import create_ticket_schema


OPERATIONS_VERSION = 14


class DraftError(CartError):
    """La operación no se puede aplicar al estado actual del pedido."""


@dataclass(frozen=True)
class DraftOrder:
    id: str
    revision: int
    updated_at: str
    lines: tuple[CartLine, ...]

    @property
    def total(self) -> Decimal:
        return lines_total(self.lines)


class RecoveryRequired(DraftError):
    """Hace falta una decisión explícita antes de reemplazar el archivo."""


def marker(path):
    return path.with_name("operativa.existe")


class DraftStore:
    def __init__(self, path: Path):
        self.path = path
        guarded = path.name == OPERATIONS_FILENAME
        exists = path.exists()
        if guarded and not exists and marker(path).exists():
            raise RecoveryRequired("Falta la base operativa de este puesto.")
        with closing(self.connect(create=not exists)) as db, db:
            if guarded and exists:
                if (not path.stat().st_size or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or db.execute("PRAGMA user_version").fetchone()[0] == 0):
                    raise RecoveryRequired("La base operativa está dañada o vacía.")
            db.execute("BEGIN IMMEDIATE")
            version, = db.execute("PRAGMA user_version").fetchone()
            if version > OPERATIONS_VERSION:
                raise DraftError("Esta base operativa requiere una versión más nueva de Mostral.")
            if version == 0:
                self._create_draft_schema(db)
            if version < 2:
                create_checkout_schema(db)
            if version < 3:
                migrate_outbox(db)
            if version < 4:
                create_credit_schema(db)
            if version < 5:
                create_cash_schema(db)
            if version < 6:
                create_billing_schema(db)
            if version < 7:
                create_correction_schema(db)
            if version < 8:
                create_intake_schema(db)
            if version < 9:
                create_catalog_report_schema(db)
            if version < 10:
                create_ticket_schema(db)
            if version < 11:
                # NULL distingue un intento anterior de una declaración sin referencia ("").
                if "declared_reference" not in {row[1] for row in db.execute("PRAGMA table_info(electronic_attempt)")}:
                    db.execute("ALTER TABLE electronic_attempt ADD COLUMN declared_reference TEXT")
                migrate_accounts(db)
                from mostrador.supplier_payments import create_schema
                create_schema(db)
            if version < 12:
                migrate_credit_recovery(db)
                db.execute("""CREATE TABLE IF NOT EXISTS operator_name (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS sequence_floor (
                    station_id TEXT, shift_id TEXT, seq INTEGER NOT NULL, checked INTEGER NOT NULL,
                    PRIMARY KEY(station_id, shift_id))""")
                db.execute("""CREATE TABLE IF NOT EXISTS recovery (
                    id INTEGER PRIMARY KEY CHECK(id=1), station_id TEXT)""")
            if version < 13:
                from mostrador.recovery_log import migrate_log
                migrate_log(db)
            if version < 14:
                if version >= 2:
                    create_qr_schema(db)
                db.execute(f"PRAGMA user_version = {OPERATIONS_VERSION}")
            if guarded:
                db.execute("SELECT request_id, started_at, state, manual_reference FROM qr_attempt LIMIT 0")
                db.execute("SELECT id, revision FROM draft_order LIMIT 0")
                db.execute("SELECT operation_id, station_sale_seq FROM local_sale LIMIT 0")
                db.execute("SELECT state FROM sale_outbox LIMIT 0")
                db.execute("SELECT command, review FROM credit_operation LIMIT 0")
                db.execute("SELECT station_id, shift_id, seq, checked FROM sequence_floor LIMIT 0")
                db.execute("SELECT station_id FROM recovery LIMIT 0")
        if guarded and not marker(path).exists():
            marker(path).touch(exist_ok=False)

    @staticmethod
    def _create_draft_schema(db):
        db.execute("""
            CREATE TABLE draft_order (
                id TEXT PRIMARY KEY NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('active', 'paused')),
                revision INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE UNIQUE INDEX one_active_draft ON draft_order(state) WHERE state = 'active'")
        db.execute("""
            CREATE TABLE draft_line (
                order_id TEXT NOT NULL REFERENCES draft_order(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT,
                presentation TEXT,
                internal_code TEXT,
                catalog_revision TEXT,
                sale_mode TEXT,
                category_id INTEGER NOT NULL,
                category_name TEXT NOT NULL,
                description TEXT NOT NULL,
                reference_price TEXT NOT NULL,
                price_base TEXT,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                net_grams INTEGER CHECK (net_grams > 0),
                PRIMARY KEY (order_id, position)
            )
        """)

    def connect(self, *, create=False):
        # Una desaparición en plena jornada tampoco debe crear una SQLite vacía.
        create = create or (not self.path.exists() and not marker(self.path).exists())
        db = sqlite3.connect(self.path) if create else sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @staticmethod
    def _read_order(db, header) -> DraftOrder:
        order_id, revision, updated_at = header
        rows = db.execute("""
            SELECT product_id, product_name, presentation, internal_code, catalog_revision, sale_mode,
                   category_id, category_name, description, reference_price, price_base, quantity, net_grams
            FROM draft_line WHERE order_id = ? ORDER BY position
        """, (order_id,))
        lines = []
        for row in rows:
            product = ProductSnapshot(*row[:6]) if row[0] is not None else None
            category_id, category_name, description, price, base, quantity, grams = row[6:]
            lines.append(CartLine(product, category_id, category_name, description, Decimal(price), base, quantity, grams))
        return DraftOrder(order_id, revision, updated_at, tuple(lines))

    def active(self) -> DraftOrder | None:
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            header = db.execute("SELECT id, revision, updated_at FROM draft_order WHERE state = 'active'").fetchone()
            return self._read_order(db, header) if header is not None else None

    def set_aside_credit(self):
        # Conservar el pedido, sus pagos y el vínculo hasta recuperar el recibo.
        with closing(self.connect()) as db, db:
            if db.execute("PRAGMA user_version").fetchone()[0] < 4:
                return 0
            return db.execute("""
                UPDATE draft_order SET state='paused' WHERE state='active'
                  AND id IN (SELECT order_id FROM credit_operation WHERE received_at IS NULL)
            """).rowcount

    def paused(self) -> list[DraftOrder]:
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            headers = db.execute("""
                SELECT id, revision, updated_at FROM draft_order
                WHERE state = 'paused'
                  AND NOT EXISTS (SELECT 1 FROM credit_operation WHERE order_id = draft_order.id)
                ORDER BY updated_at DESC, id
            """)
            return [self._read_order(db, header) for header in headers]

    @staticmethod
    def _check_active(db, order: DraftOrder | None):
        current = db.execute("SELECT id, revision FROM draft_order WHERE state = 'active'").fetchone()
        expected = (order.id, order.revision) if order is not None else None
        if current != expected:
            raise DraftError("El pedido en curso cambió en otra ventana. Volvé a abrir el carrito.")

    @staticmethod
    def _check_paused(db, order: DraftOrder):
        if db.execute("""
            SELECT 1 FROM draft_order WHERE id = ? AND revision = ? AND state = 'paused'
        """, (order.id, order.revision)).fetchone() is None:
            raise DraftError("El pedido pausado cambió. Volvé a abrir la lista.")

    def for_checkout(self, db, order: DraftOrder) -> DraftOrder:
        self._check_active(db, order)
        header = db.execute("SELECT id, revision, updated_at FROM draft_order WHERE id = ?", (order.id,)).fetchone()
        return self._read_order(db, header)

    @staticmethod
    def _check_credit_pending(db, order: DraftOrder):
        if db.execute("SELECT 1 FROM credit_operation WHERE order_id = ?", (order.id,)).fetchone():
            raise DraftError("La compra fiada espera confirmación. Consultá su resultado en Cobrar.")

    @staticmethod
    def _check_editable(db, order: DraftOrder):
        DraftStore._check_credit_pending(db, order)
        if db.execute("SELECT 1 FROM electronic_attempt WHERE order_id = ?", (order.id,)).fetchone():
            raise DraftError("El pedido tiene un pago electrónico registrado. Revisalo en Cobrar.")

    @staticmethod
    def _transition(db, order: DraftOrder, state: str) -> DraftOrder:
        updated = replace(order, revision=order.revision + 1, updated_at=datetime.now(timezone.utc).isoformat())
        db.execute("UPDATE draft_order SET state = ?, revision = ?, updated_at = ? WHERE id = ?",
                   (state, updated.revision, updated.updated_at, updated.id))
        return updated

    @staticmethod
    def _line_row(order_id, position, line):
        product = line.product
        snapshot = (None,) * 6 if product is None else (
            product.id, product.name, product.presentation, product.internal_code,
            product.catalog_revision, product.sale_mode,
        )
        return (order_id, position, *snapshot, line.category_id, line.category_name, line.description,
                str(line.reference_price), line.price_base, line.quantity, line.net_grams)

    def save_active(self, order: DraftOrder | None, lines: tuple[CartLine, ...]) -> DraftOrder:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_active(db, order)
            if order is None:
                order = DraftOrder(uuid4().hex, 1, datetime.now(timezone.utc).isoformat(), lines)
                db.execute("INSERT INTO draft_order VALUES (?, 'active', ?, ?)",
                           (order.id, order.revision, order.updated_at))
            else:
                self._check_editable(db, order)
                order = self._transition(db, replace(order, lines=lines), "active")
                db.execute("DELETE FROM draft_line WHERE order_id = ?", (order.id,))
            db.executemany("""
                INSERT INTO draft_line (
                    order_id, position, product_id, product_name, presentation, internal_code, catalog_revision,
                    sale_mode, category_id, category_name, description, reference_price, price_base, quantity, net_grams
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (self._line_row(order.id, position, line) for position, line in enumerate(lines)))
        return order

    def pause(self, order: DraftOrder):
        if not order.lines:
            raise DraftError("Agregá un renglón antes de pausar el pedido.")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_active(db, order)
            self._check_credit_pending(db, order)
            self._transition(db, order, "paused")

    def recover(self, current: DraftOrder | None, order: DraftOrder) -> DraftOrder:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_active(db, current)
            self._check_paused(db, order)
            self._check_credit_pending(db, order)
            if current is not None:
                self._check_credit_pending(db, current)
                if current.lines:
                    self._transition(db, current, "paused")
                else:
                    db.execute("DELETE FROM draft_order WHERE id = ?", (current.id,))
            return self._transition(db, order, "active")

    def cancel(self, order: DraftOrder, *, paused: bool = False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if paused:
                self._check_paused(db, order)
            else:
                self._check_active(db, order)
            self._check_editable(db, order)
            db.execute("DELETE FROM draft_order WHERE id = ?", (order.id,))


class DraftCart(Cart):
    def __init__(self, store: DraftStore):
        super().__init__()
        self.store = store
        self.order = None
        self.store.set_aside_credit()
        self.reload()

    def _load(self, order: DraftOrder | None):
        self.order = order
        self.lines = order.lines if order is not None else ()
        self.history.clear()

    def reload(self) -> bool:
        current = self.store.active()
        if current == self.order:
            return False
        self._load(current)
        return True

    def _set_lines(self, lines: tuple[CartLine, ...]):
        self.order = self.store.save_active(self.order, lines)
        super()._set_lines(lines)

    def pause(self):
        if self.order is None:
            raise DraftError("El carrito está vacío.")
        self.store.pause(self.order)
        self._load(None)

    def recover(self, order: DraftOrder):
        self._load(self.store.recover(self.order, order))

    def cancel_active(self):
        if self.order is not None:
            self.store.cancel(self.order)
            self._load(None)

    def sale_completed(self):
        self._load(None)
