"""Evidencia local. Nunca se envía como parte de la orden de cobro."""
import json


def migrate_log(db):
    db.execute("""CREATE TABLE IF NOT EXISTS recovery_command (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, command TEXT NOT NULL,
        received_at TEXT, customer_id INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS recovery_person (
        operation_id TEXT PRIMARY KEY, creation_id TEXT, name TEXT NOT NULL, phone TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS recovery_shift (
        id TEXT PRIMARY KEY, register_id TEXT, business_date TEXT, opened_at TEXT)""")
    if "creation_id" not in {r[1] for r in db.execute("PRAGMA table_info(credit_account)")}:
        db.execute("ALTER TABLE credit_account ADD COLUMN creation_id TEXT")
    db.execute("""UPDATE credit_account SET creation_id=customer_id WHERE creation IS NOT NULL""")
    # En la versión 12 sólo un alta todavía pendiente conserva el UUID original.
    db.execute("""INSERT OR IGNORE INTO recovery_person
                  SELECT q.operation_id, a.creation_id, a.name, a.phone
                  FROM credit_operation q JOIN credit_account a
                    ON a.origin=q.origin AND a.station=json_extract(q.command,'$.station_id')
                   AND a.customer_id=json_extract(q.command,'$.customer_id')
                  WHERE a.creation IS NOT NULL AND q.received_at IS NULL""")


def archive(db, kind, command, received_at, customer_id=None):
    db.execute("""INSERT INTO recovery_command VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT(id) DO UPDATE SET received_at=excluded.received_at,
                  customer_id=excluded.customer_id WHERE recovery_command.received_at IS NULL""",
               (command["operation_id"], kind, json.dumps(command), received_at, customer_id))


def remember_person(db, origin, command, account=None):
    if account is None:
        row = db.execute("""SELECT creation_id, name, phone FROM credit_account
                            WHERE origin=? AND station=? AND customer_id=?""",
                         (origin, command["station_id"], command["customer_id"])).fetchone()
        if not row:
            return
    else:
        row = account.creation_id, account.name, account.phone
    db.execute("INSERT OR REPLACE INTO recovery_person VALUES (?, ?, ?, ?)", (command["operation_id"], *row))
