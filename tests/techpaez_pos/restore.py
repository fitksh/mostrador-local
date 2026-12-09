"""RPI-23: restaurar ARCA y DYS desde una copia anterior a las netbooks y conciliar por operación.

Ejecutar desde la raíz de Mostral:
    python -X utf8 -m tests.techpaez_pos.restore
Variables: RPI23_ARCA_SOURCE (ARCA con migración 0036 o posterior) y RPI23_DYS_SOURCE.
Todo es ficticio y descartable; al terminar se retira el proyecto Compose y sus volúmenes.
"""

import http.client
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mostrador import arca as arca_module  # noqa: E402
from mostrador import recovery  # noqa: E402
from mostrador.arca import ArcaClient, ArcaError, Station  # noqa: E402
from mostrador.cash import CASH_SHIFTS  # noqa: E402
from mostrador.checkout import save_sale  # noqa: E402
from mostrador.drafts import DraftStore  # noqa: E402
from mostrador.fiados import CUSTOMERS  # noqa: E402
from mostrador.sale_sync import SaleOutbox, _deliver  # noqa: E402

PROJECT = ["docker", "compose", "--env-file", "NUL", "-p", "mostral-rpi23-qa",
           "-f", "tests/techpaez_pos/compose.restore.yml"]
ORIGIN = "https://127.0.0.1:18836"
WORK = ROOT / ".local" / "rpi-23"
FAILED = []


class PlainConnection(http.client.HTTPConnection):
    """La réplica no termina TLS: misma API que HTTPSConnection, sin cifrado."""

    def __init__(self, host, port=None, *, timeout=None, context=None):
        super().__init__(host, port, timeout=timeout)


arca_module.http.client.HTTPSConnection = PlainConnection  # sólo dentro de este ensayo


def compose(*args, input_text=None, profile=None, binary=False):
    command = [*PROJECT, *(["--profile", profile] if profile else []), *args]
    result = subprocess.run(command, cwd=ROOT, input=input_text, capture_output=True,
                            text=not binary, encoding=None if binary else "utf-8")
    if result.returncode:
        raise SystemExit(f"Falló {' '.join(args)}:\n{result.stdout}\n{result.stderr}")
    return result.stdout


def python_in(service, script):
    return json.loads(compose("exec", "-T", service, "python", "-", input_text=script))


def psql(service, sql):
    return compose("exec", "-T", service, "psql", "-v", "ON_ERROR_STOP=1", "-U", "qa", "-d", "qa", "-qAt",
                   "-c", sql).strip()


def wait_health(seconds=60):
    for _ in range(seconds):
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", 18836, timeout=2)) as connection:
                connection.request("GET", "/health")
                if json.loads(connection.getresponse().read()).get("status") == "ok":
                    return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise SystemExit("ARCA no respondió")


def check(title, condition, detail=""):
    print(f"{'OK ' if condition else 'ERR'} {title}{': ' + detail if detail else ''}", flush=True)
    if not condition:
        FAILED.append(title)


def now():
    return datetime.now(timezone.utc)


SEED_ARCA = """
import json
from secrets import token_urlsafe
from uuid import uuid4
from app.core.database import SessionLocal
from app.services import credits
from app.services.mostral_pos_access import provision_operator, provision_station
from app.services.mostral_pos_cash import assign_station, create_cash_register
permissions = ['sell', 'open_cash', 'close_cash', 'move_cash', 'read_credit', 'sell_on_account', 'collect_credit']
result = {}
with SessionLocal() as db:
    registers = {name: create_cash_register(db, name) for name in ('Cajón QA 1', 'Cajón QA 2')}
    for name, register in (('Cristi', 'Cajón QA 1'), ('Kirchner', 'Cajón QA 1'), ('Netbook2', 'Cajón QA 2')):
        station, token, _ = provision_station(db, name=name + ' RPI-23')
        assign_station(db, station, registers[register])
        user, password = name.lower() + '-rpi23', token_urlsafe(20)
        provision_operator(db, username=user, password=password, permissions=permissions)
        result[name] = [token, user, password]
    account = credits.save_customer(db, {'entry_key': str(uuid4()), 'name': 'Cliente ficticio RPI-23',
        'alias': 'Cuenta RPI-23', 'phone': '', 'distinct_person': '1'})
    result['account'] = account.id
print(json.dumps(result))
"""

SEED_DYS = """
import json, os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from catalog.models import Category, Product
category = Category.objects.create(name='Categoría RPI-23', slug='categoria-rpi23')
for index, price in enumerate((700, 1200, 350), 1):
    Product.objects.create(category=category, name=f'Producto RPI-23 {index}', barcode=f'0099{index:04d}',
                           retail_price=price, sale_unit='unidad', sale_mode_override='unit', is_web_visible=False)
print(json.dumps(Product.objects.count()))
"""

CATALOG_SQL = ("SELECT count(*) || ':' || md5(coalesce(string_agg(id || '|' || name || '|' || retail_price, ',' "
               "ORDER BY id), '')) FROM catalog_product")


class Netbook:
    def __init__(self, name, credentials, profile):
        token, self.user, self.password = credentials
        self.name, self.profile = name, profile
        profile.mkdir(parents=True, exist_ok=True)
        self.client = ArcaClient(Station(name, ORIGIN, token), profile / "sin-ca.pem")
        self.drafts = DraftStore(profile / "mostral.sqlite3")
        self.seq = 0
        self.login()

    def login(self):
        self.session = self.client.login(self.user, self.password)

    @property
    def info(self):
        return self.session.info

    def open_shift(self, opening_cash):
        shift_id = str(uuid4())
        command = dict(operation_id=shift_id, station_id=str(self.info.station_id),
                       operator_id=str(self.info.operator_id), occurred_at=now().isoformat(),
                       cash_register_id=str(self.info.cash_register_id), opening_cash=f"{opening_cash:.2f}")
        self.client.request("POST", CASH_SHIFTS, (201, 200), body=command, operator_token=self.session.token)
        return shift_id

    def sell(self, shift_id, amount, *, customer_id=None):
        """Guarda la venta en la cola local exactamente como la deja el cobro de Mostral."""
        self.seq += 1
        operation_id, total = str(uuid4()), f"{Decimal(amount):.2f}"
        payments = ([{"method": "on_account", "amount": total}] if customer_id else
                    [{"method": "cash", "amount": total, "tendered": total, "change": "0.00"}])
        snapshot = {"catalog_revision": "qa-rpi23", "payments": payments,
                    "lines": [{"product": None, "description": "Venta ficticia", "category_name": "Varios",
                               "amount": total}]}
        if customer_id:
            snapshot["customer_id"] = customer_id
        row = (operation_id, 1, str(self.info.station_id), str(self.info.operator_id), shift_id,
               str(self.info.cash_register_id), now().date().isoformat(), now().isoformat(), self.seq, total,
               "0.00" if customer_id else total, "0.00", json.dumps(snapshot))
        with closing(self.drafts.connect()) as db, db:
            save_sale(db, row)
            db.execute("INSERT INTO sale_outbox (operation_id, state) VALUES (?, 'pending')", (operation_id,))
        return operation_id

    def sync(self):
        """El mismo ciclo de la cola de Mostral: reclamar, entregar y registrar el resultado."""
        outbox, sent = SaleOutbox(self.drafts, clock=lambda: time.time() + 10_000), 0
        while (delivery := outbox.claim(self.info)) is not None:
            outbox.finish(delivery, received_at=_deliver(self.client, delivery, self.session.token))
            sent += 1
        return sent

    def collect(self, shift_id, customer_id, amount):
        operation_id = str(uuid4())
        command = dict(operation_id=operation_id, station_id=str(self.info.station_id),
                       operator_id=str(self.info.operator_id), shift_id=shift_id, occurred_at=now().isoformat(),
                       customer_id=customer_id, amount=f"{amount:.2f}",
                       payments=[{"method": "cash", "amount": f"{amount:.2f}", "tendered": f"{amount:.2f}",
                                  "change": "0.00"}])
        with closing(self.drafts.connect()) as db, db:
            db.execute("INSERT INTO credit_operation (operation_id, kind, origin, command) "
                       "VALUES (?, 'credit_payment', ?, ?)", (operation_id, ORIGIN, json.dumps(command)))
        receipt = self.client.request("POST", f"{CUSTOMERS}/{customer_id}/payments", (201, 200), body=command,
                                      operator_token=self.session.token)
        with closing(self.drafts.connect()) as db, db:
            db.execute("UPDATE credit_operation SET received_at = ? WHERE operation_id = ?",
                       (recovery.normalize_cutoff(receipt["received_at"]), operation_id))
        return operation_id

    def pending(self):
        with closing(self.drafts.connect()) as db:
            return db.execute("SELECT count(*) FROM sale_outbox WHERE state = 'pending'").fetchone()[0]


def central_state(service):
    sales = psql(service, "SELECT count(*), coalesce(sum(total), 0) FROM pos_sales")
    shifts = psql(service, "SELECT count(*) FROM pos_cash_shifts")
    payments = psql(service, "SELECT count(*), coalesce(sum(amount), 0) FROM pos_credit_payments")
    balance = psql(service, "SELECT coalesce(sum(delta), 0) || '|' || count(*) FROM credit_movements WHERE deleted_at IS NULL")
    operations = psql(service, "SELECT count(*), count(DISTINCT id) FROM pos_operations")
    return dict(sales=sales, shifts=shifts, payments=payments, balance=balance, operations=operations)


def main():
    for variable in ("RPI23_ARCA_SOURCE", "RPI23_DYS_SOURCE"):
        os.environ[variable] = str(Path(os.environ[variable]).resolve()).replace("\\", "/")
    compose("--profile", "restaurado", "down", "-v")
    shutil.rmtree(WORK, ignore_errors=True)
    (WORK / "copias").mkdir(parents=True)
    try:
        compose("up", "-d", "--pull", "never", "arca-db", "arca", "dys-db", "dys")
        wait_health()
        for _ in range(60):
            if "catalog" in compose("exec", "-T", "dys", "python", "manage.py", "showmigrations", "catalog"):
                break
            time.sleep(1)
        seed = python_in("arca", SEED_ARCA)
        account = seed["account"]
        python_in("dys", SEED_DYS)
        cristi = Netbook("Cristi", seed["Cristi"], WORK / "perfil-cristi")
        kirchner = Netbook("Kirchner", seed["Kirchner"], WORK / "perfil-kirchner")
        netbook2 = Netbook("Netbook2", seed["Netbook2"], WORK / "perfil-netbook2")

        # 1. Antes de la copia: turno, ventas en efectivo, una fiada y un abono.
        shift1 = cristi.open_shift(1000)
        cristi.sell(shift1, 700)
        cristi.sell(shift1, 1500, customer_id=account)
        kirchner.sell(shift1, 300)
        cristi.sync(), kirchner.sync()
        cristi.collect(shift1, account, 500)

        # 2. Copia del servidor (Duplicati toma este mismo pg_dump en la Raspberry).
        time.sleep(1)
        cutoff = now()
        started = time.monotonic()
        (WORK / "copias" / "arca.dump").write_bytes(
            compose("exec", "-T", "arca-db", "pg_dump", "-Fc", "-U", "qa", "qa", binary=True))
        (WORK / "copias" / "dys.dump").write_bytes(
            compose("exec", "-T", "dys-db", "pg_dump", "-Fc", "-U", "qa", "qa", binary=True))
        dump_seconds = time.monotonic() - started
        catalog_at_backup = psql("dys-db", CATALOG_SQL)
        at_backup = central_state("arca-db")
        time.sleep(1)

        # 3. Después de la copia: más ventas confirmadas, otra fiada, otro abono y un turno nuevo.
        late_session = Netbook("Kirchner", seed["Kirchner"], WORK / "perfil-kirchner-sesion")
        cristi.sell(shift1, 900)
        cristi.sell(shift1, 2000, customer_id=account)
        kirchner.sell(shift1, 400)
        cristi.sync(), kirchner.sync()
        cristi.collect(shift1, account, 1000)
        shift2 = netbook2.open_shift(500)
        netbook2.sell(shift2, 1100)
        netbook2.sell(shift2, 650)
        netbook2.sync()
        psql("dys-db", "UPDATE catalog_product SET retail_price = retail_price + 50 WHERE barcode = '00990001'")
        # 4. Se corta la red: estas ventas quedan pendientes en las netbooks.
        pending_cristi = cristi.sell(shift1, 250)
        pending_kirchner = kirchner.sell(shift1, 350)
        before_crash = central_state("arca-db")
        expected_sales = int(before_crash["sales"].split("|")[0]) + 2
        expected_total = Decimal(before_crash["sales"].split("|")[1]) + 600
        print("Origen antes de perderlo:", before_crash, flush=True)
        print("Origen en la copia:", at_backup, flush=True)

        # 5. Se pierde el servidor con sus volúmenes.
        crash = time.monotonic()
        compose("rm", "-sfv", "arca", "arca-db", "dys", "dys-db")
        compose("down", "-v")

        # 6. Servidor nuevo: restaurar ambas copias en bases vacías.
        compose("up", "-d", "--pull", "never", "arca-db-nueva", "dys-db-nueva", profile="restaurado")
        for service, name in (("arca-db-nueva", "arca.dump"), ("dys-db-nueva", "dys.dump")):
            for _ in range(30):
                if subprocess.run([*PROJECT, "exec", "-T", service, "pg_isready", "-U", "qa"],
                                  cwd=ROOT, capture_output=True).returncode == 0:
                    break
                time.sleep(1)
            restore = subprocess.run([*PROJECT, "exec", "-T", service, "pg_restore", "-U", "qa", "-d", "qa",
                                      "--no-owner", "--exit-on-error"], cwd=ROOT,
                                     input=(WORK / "copias" / name).read_bytes(), capture_output=True)
            check(f"pg_restore {name}", restore.returncode == 0, restore.stderr.decode(errors="replace")[-300:])
        compose("up", "-d", "--pull", "never", "arca-nueva", profile="restaurado")
        wait_health()
        restored_seconds = time.monotonic() - crash
        check("Catálogo DYS igual al de la copia",
              psql("dys-db-nueva", CATALOG_SQL) == catalog_at_backup, catalog_at_backup)
        restored = central_state("arca-db-nueva")
        check("ARCA restaurada igual a la copia", restored == at_backup, str(restored))

        # 7. Credenciales: los tokens de puesto de la copia siguen; la sesión emitida después no.
        try:
            late_session.client.request("GET", "/api/mostral/pos/v1/session", 200,
                                        operator_token=late_session.session.token)
            check("Sesión posterior a la copia rechazada", False)
        except ArcaError as error:
            check("Sesión posterior a la copia rechazada", error.status == 401, f"HTTP {error.status}")

        # 8. Perfiles nuevos: cada netbook se reinstala con su base local y vuelve a iniciar sesión.
        boxes = []
        for box in (cristi, kirchner, netbook2):
            target = WORK / f"nuevo-{box.profile.name}"
            target.mkdir()
            shutil.copy2(box.profile / "mostral.sqlite3", target / "mostral.sqlite3")
            fresh = Netbook(box.name, seed[box.name], target)
            fresh.seq = box.seq
            boxes.append(fresh)
        originals = (cristi, kirchner, netbook2)
        cristi, kirchner, netbook2 = boxes

        # 9. Conciliación por operación.
        plans = {box.name: recovery.build_plan(box.drafts, cutoff) for box in boxes}
        for name, plan in plans.items():
            print(f"Plan {name}:", plan.summary(), flush=True)
        missing = recovery.missing_shifts(netbook2.client, netbook2.session.token, plans["Netbook2"])
        check("Turno abierto después de la copia detectado como faltante", missing == [shift2], str(missing))
        try:
            recovery.replay(netbook2.client, netbook2.session.token, plans["Netbook2"])
            check("Venta de un turno faltante no se acepta sin reabrirlo", False)
        except ArcaError as error:
            check("Venta de un turno faltante no se acepta sin reabrirlo", error.status in (404, 409, 422),
                  f"HTTP {error.status} {error.code}")
        first = plans["Netbook2"].shifts[shift2][2]
        reopened = recovery.reopen_shift(
            netbook2.client, netbook2.session.token, shift_id=shift2, station_id=str(netbook2.info.station_id),
            operator_id=str(netbook2.info.operator_id), cash_register_id=str(netbook2.info.cash_register_id),
            opening_cash=Decimal(500), occurred_at=datetime.fromisoformat(first) - timedelta(seconds=1))
        check("Turno faltante reabierto con su mismo ID", reopened.get("resource_id") == shift2, str(reopened))
        try:
            recovery.replay(cristi.client, cristi.session.token, plans["Cristi"])
            check("Reenvío con una sesión iniciada después de las ventas rechazado", False)
        except ArcaError as error:
            check("Reenvío con una sesión iniciada después de las ventas rechazado",
                  (error.status, error.code) == (409, "reconciliation_required"), f"HTTP {error.status} {error.code}")
        # Mostral conserva la sesión del operador mientras está abierto. Si esa sesión es anterior a la copia,
        # existe en la base restaurada y cubre la hora de cada venta.
        for fresh, original in zip(boxes, originals):
            fresh.session = original.session
        try:
            recovery.replay(netbook2.client, netbook2.session.token, plans["Netbook2"])
            check("Ventas del turno reabierto rechazadas: ARCA lo abre con la hora actual", False)
        except ArcaError as error:
            check("Ventas del turno reabierto rechazadas: ARCA lo abre con la hora actual",
                  (error.status, error.code) == (409, "reconciliation_required"), f"HTTP {error.status} {error.code}")
        recoverable = (cristi, kirchner)
        results = {box.name: recovery.replay(box.client, box.session.token, plans[box.name]) for box in recoverable}
        print("Reenvío:", results, flush=True)
        check("Ventas y abono confirmados después de la copia recuperados",
              results == {"Cristi": {"present": 0, "restored": 3}, "Kirchner": {"present": 0, "restored": 1}})
        resent = {box.name: box.sync() for box in recoverable}
        check("Pendientes reenviados por la cola normal", resent == {"Cristi": 1, "Kirchner": 1}, str(resent))
        reconciled_seconds = time.monotonic() - crash

        # 10. Repetir todo no duplica nada.
        again = {box.name: recovery.replay(box.client, box.session.token, plans[box.name]) for box in recoverable}
        check("Segunda conciliación sin envíos nuevos", all(r["restored"] == 0 for r in again.values()), str(again))
        final = central_state("arca-db-nueva")
        print("Restaurado y conciliado:", final, flush=True)
        blocked = Decimal("1750.00")
        check("Ventas y total igual al origen más pendientes, menos el turno reabierto",
              final["sales"] == f"{expected_sales - 2}|{expected_total - blocked:.2f}", final["sales"])
        check("Abonos iguales al origen", final["payments"] == before_crash["payments"], final["payments"])
        check("Saldo de Fiados igual al origen", final["balance"] == before_crash["balance"], final["balance"])
        check("Sin operaciones duplicadas", len(set(final["operations"].split("|"))) == 1, final["operations"])
        check("Turnos iguales al origen", final["shifts"] == before_crash["shifts"], final["shifts"])
        check("Las dos ventas pendientes quedaron en ARCA",
              psql("arca-db-nueva", f"SELECT count(*) FROM pos_sales WHERE id IN "
                                    f"('{pending_cristi}', '{pending_kirchner}')") == "2")
        check("Netbooks recuperables sin cola pendiente", all(box.pending() == 0 for box in recoverable))
        check("Las ventas bloqueadas siguen guardadas en Netbook2",
              len(recovery.build_plan(netbook2.drafts, cutoff).operations) == 2)
        lost_catalog = psql("dys-db-nueva", "SELECT retail_price FROM catalog_product WHERE barcode = '00990001'")
        print(f"\nMedición: pg_dump {dump_seconds:.1f} s; servidor nuevo con ambas copias {restored_seconds:.1f} s; "
              f"conciliación {reconciled_seconds:.1f} s desde la pérdida.", flush=True)
        print("Pérdida en ARCA: 0 ventas y 0 abonos de turnos y sesiones anteriores a la copia. Quedan sin reenviar, "
              "guardadas en la netbook, 2 ventas ($1750) del turno abierto después de la copia. Requiere a una "
              "persona: fondo de apertura, movimientos, arqueos y cierre posteriores a la copia.", flush=True)
        print(f"Pérdida en DYS: cambios de catálogo posteriores a la copia (precio de prueba volvió a {lost_catalog}).",
              flush=True)
    finally:
        compose("--profile", "restaurado", "down", "-v")
    print("\nRESULTADO:", "FALLÓ " + ", ".join(FAILED) if FAILED else "restauración y conciliación correctas")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
