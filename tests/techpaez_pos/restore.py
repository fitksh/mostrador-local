"""RPI-23: restaurar ARCA y DYS desde una copia anterior a las netbooks y conciliar por operación.

Ejecutar desde la raíz de Mostral:
    python -X utf8 -m tests.techpaez_pos.restore
Variables: RPI23_ARCA_SOURCE (ARCA con migración 0058 o posterior, ARCA-99) y RPI23_DYS_SOURCE.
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
from mostrador.fiados import CUSTOMERS, FiadosClient  # noqa: E402
from mostrador.recovery_log import remember_person  # noqa: E402
from mostrador.sale_sync import SaleOutbox, _deliver  # noqa: E402

PROJECT = ["docker", "compose", "--env-file", "NUL", "-p", "mostral-rpi23-qa",
           "-f", "tests/techpaez_pos/compose.restore.yml"]
ORIGIN = "https://127.0.0.1:18846"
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
            with closing(http.client.HTTPConnection("127.0.0.1", 18846, timeout=2)) as connection:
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
        self.business_dates = {}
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
        if shift_id not in self.business_dates:
            shift = self.client.request("GET", f"{CASH_SHIFTS}/{shift_id}", 200, operator_token=self.session.token)
            self.business_dates[shift_id] = shift["business_date"]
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
               str(self.info.cash_register_id), self.business_dates[shift_id], now().isoformat(), self.seq, total,
               "0.00" if customer_id else total, "0.00", json.dumps(snapshot))
        with closing(self.drafts.connect()) as db, db:
            if customer_id:
                remember_person(db, ORIGIN, dict(operation_id=operation_id),
                                FiadosClient(self.client, self.session).account(customer_id))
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
            remember_person(db, ORIGIN, command, FiadosClient(self.client, self.session).account(customer_id))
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
        operations_before = int(psql("arca-db-nueva", "SELECT count(*) FROM pos_operations"))
        try:
            recovery.replay(cristi.client, cristi.session.token, plans["Cristi"])
            check("Reenvío directo rechazado (sesión nueva o Fiados)", False)
        except (ArcaError, ValueError) as error:
            check("Reenvío directo rechazado (sesión nueva o Fiados)",
                  isinstance(error, ValueError) or error.code == "reconciliation_required", str(error))
        # ARCA admite dos minutos de diferencia de reloj: si el ensayo es más rápido, la venta en efectivo
        # anterior al fiado puede entrar por la API. El importador la tiene que informar como presente.
        direct = int(psql("arca-db-nueva", "SELECT count(*) FROM pos_operations")) - operations_before

        # ARCA-71: cada netbook exporta su plan y una persona lo importa en la consola del servidor, con la
        # identidad y la hora originales. El turno que falta se reabre con el fondo que ella declara.
        def import_recovery(box, *opening_cash):
            plan = json.dumps(recovery.export_plan(box.drafts, cutoff))
            target = f"/tmp/recuperacion-{box.name.lower()}.json"
            compose("exec", "-T", "arca-nueva", "sh", "-c", f"cat > {target}", input_text=plan)
            args = [f"--opening-cash={item}" for item in opening_cash]
            return json.loads(compose("exec", "-T", "arca-nueva", "python", "-m", "app.manage_mostral_pos", "import-recovery",
                           target, "--by", "Encargada QA RPI-23", "--note", "Copia restaurada en el ensayo ARCA-71",
                           "--apply", *args))

        failed = subprocess.run([*PROJECT, "--profile", "restaurado", "exec", "-T", "arca-nueva", "sh", "-c",
                                 "python -m app.manage_mostral_pos import-recovery /dev/stdin --by QA --note prueba"],
                                cwd=ROOT, input=json.dumps(recovery.export_plan(netbook2.drafts, cutoff)),
                                capture_output=True, text=True, encoding="utf-8")
        check("Importación sin fondo declarado para el turno faltante rechazada",
              failed.returncode == 2 and shift2 in failed.stdout and json.loads(failed.stdout)["dry_run"],
              failed.stderr.strip()[-200:])
        imports = {"Netbook2": import_recovery(netbook2, f"{shift2}=500"),
                   "Cristi": import_recovery(cristi), "Kirchner": import_recovery(kirchner)}
        for name, output in imports.items():
            print(f"Importación {name}:", output, flush=True)
        check("Importación con sesiones nuevas: turno reabierto, ventas, abono y pendientes",
              {key: (out["shifts_reopened"], out["imported"] + out["present"]) for key, out in imports.items()}
              == {"Netbook2": (1, 2), "Cristi": (0, 4), "Kirchner": (0, 2)}
              and direct == imports["Cristi"]["present"] <= 1
              and not any(out["decisions"] for out in imports.values()), str(imports))
        resent = {box.name: box.sync() for box in boxes}
        check("La cola normal recibe el recibo importado de las pendientes",
              resent == {"Cristi": 1, "Kirchner": 1, "Netbook2": 0}, str(resent))
        reconciled_seconds = time.monotonic() - crash

        # 10. Repetir todo no duplica nada.
        again = {"Cristi": import_recovery(cristi), "Kirchner": import_recovery(kirchner),
                 "Netbook2": import_recovery(netbook2)}
        check("Segunda importación sin operaciones nuevas", all(out["imported"] == out["shifts_reopened"] == 0
              and not out["decisions"] for out in again.values()), str(again))
        replayed = {box.name: recovery.replay(box.client, box.session.token, plans[box.name]) for box in boxes}
        check("Reenvío por la API con sesión nueva: todo presente, sin envíos",
              all(r["restored"] == 0 for r in replayed.values()), str(replayed))
        final = central_state("arca-db-nueva")
        print("Restaurado y conciliado:", final, flush=True)
        check("Ventas y total iguales al origen más las pendientes",
              final["sales"] == f"{expected_sales}|{expected_total:.2f}", final["sales"])
        check("Abonos iguales al origen", final["payments"] == before_crash["payments"], final["payments"])
        check("Saldo de Fiados igual al origen", final["balance"] == before_crash["balance"], final["balance"])
        check("Sin operaciones duplicadas", len(set(final["operations"].split("|"))) == 1, final["operations"])
        check("Turnos iguales al origen", final["shifts"] == before_crash["shifts"], final["shifts"])
        check("Fondo del turno reabierto igual al declarado",
              psql("arca-db-nueva", f"SELECT opening_cash FROM pos_cash_shifts WHERE id = '{shift2}'") == "500.00")
        check("Turno reabierto con hora anterior a su primera venta",
              psql("arca-db-nueva", f"SELECT bool_and(c.opened_at <= o.occurred_at) FROM pos_cash_shifts c "
                                    f"JOIN pos_sales s ON s.shift_id = c.id JOIN pos_operations o ON o.id = s.id "
                                    f"WHERE c.id = '{shift2}'") == "t")
        audit = psql("arca-db-nueva", "SELECT kind || ':' || count(*) FROM pos_recovery_imports "
                     "WHERE imported_by = 'Encargada QA RPI-23' GROUP BY kind ORDER BY kind")
        check("Auditoría de cada importación", audit.split() == ["credit_payment:1", "open_shift:1", f"sale:{7 - direct}"], audit)
        check("Las dos ventas pendientes quedaron en ARCA",
              psql("arca-db-nueva", f"SELECT count(*) FROM pos_sales WHERE id IN "
                                    f"('{pending_cristi}', '{pending_kirchner}')") == "2")
        check("Netbooks sin cola pendiente", all(box.pending() == 0 for box in boxes))
        lost_catalog = psql("dys-db-nueva", "SELECT retail_price FROM catalog_product WHERE barcode = '00990001'")
        print(f"\nMedición: pg_dump {dump_seconds:.1f} s; servidor nuevo con ambas copias {restored_seconds:.1f} s; "
              f"conciliación {reconciled_seconds:.1f} s desde la pérdida.", flush=True)
        print("Pérdida en ARCA: 0 ventas y 0 abonos, también los del turno abierto después de la copia y los "
              "reenviados con una sesión nueva. Requiere a una persona: declarar el fondo del turno reabierto y "
              "volver a cargar movimientos, arqueos y cierres posteriores a la copia.", flush=True)
        print(f"Pérdida en DYS: cambios de catálogo posteriores a la copia (precio de prueba volvió a {lost_catalog}).",
              flush=True)
    finally:
        compose("--profile", "restaurado", "down", "-v")
    print("\nRESULTADO:", "FALLÓ " + ", ".join(FAILED) if FAILED else "restauración y conciliación correctas")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
