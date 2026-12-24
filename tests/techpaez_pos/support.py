"""Controles y servicios ficticios para el circuito Windows de MOST-26."""

import hashlib
import http.client
import ipaddress
import json
import os
import ssl
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mostrador import __main__ as main_app, ui
from mostrador.arca import StationStore

ARCA_PORT, DYS_PORT = 18826, 18827
READ_TOKEN = "R" * 43
WEIGHT_CODE, UNIT_CODE = "00017300", "00700123"
CATEGORY = "Golosinas ficticias"
CUSTOMER = "Alex Ficción MOST 26"
COMMAND = ["docker", "compose", "--env-file", "NUL", "-p", "mostral-pos26-qa",
           "-f", "tests/techpaez_pos/compose.yml"]


def backend(service, script):
    guard = {
        "dys": """
import os, django
assert os.environ["POSTGRES_DB"] == "dys_most26" and os.environ["POSTGRES_HOST"] == "dys-db"
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
""",
        "arca": """
import os
assert os.environ["ENV"] == "test" and os.environ["INTEGRATIONS_MODE"] == "mock"
assert os.environ["ALLOW_LIVE_OPERATIONS"] == "false"
assert os.environ["DATABASE_URL"].endswith("@arca-db:5432/arca_most26")
""",
    }[service]
    result = subprocess.run([*COMMAND, "exec", "-T", service, "python", "-"], cwd=ROOT, input=guard + script,
                            text=True, encoding="utf-8", capture_output=True, timeout=12)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout)


def loopback(port, path, data=None):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("GET" if data is None else "POST", path, body=json.dumps(data) if data else None,
                           headers={"Content-Type": "application/json"} if data else {})
        with connection.getresponse() as response:
            body = response.read()
            if response.status != 200:
                raise RuntimeError(f"{path} devolvió HTTP {response.status}")
            return json.loads(body)


def seed():
    assert loopback(ARCA_PORT, "/health") == {"status": "ok", "environment": "test", "integrations": "mock"}
    dys = backend("dys", f"""
import hashlib, json
from pathlib import Path
from catalog.models import Category, Product
Path('/tmp/most26-read.sha256').write_text('dys-lectura ' + hashlib.sha256({READ_TOKEN!r}.encode()).hexdigest() + chr(10))
category = Category.objects.create(name={CATEGORY!r}, slug='golosinas-test-most26')
weighed = Product.objects.create(category=category, name='Confites de prueba', barcode={WEIGHT_CODE!r}, retail_price=100,
                                 sale_unit='100 gr', sale_mode_override='weight', is_web_visible=False)
unit = Product.objects.create(category=category, name='Paquete de prueba', barcode={UNIT_CODE!r}, retail_price=700,
                               sale_unit='unidad', sale_mode_override='unit', is_web_visible=False)
print(json.dumps(dict(category=category.id, unit=unit.id, weight=weighed.id)))
""")
    arca = backend("arca", f"""
import json
from secrets import token_urlsafe
from uuid import uuid4
from datetime import timedelta
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.restock import RestockProduct
from app.models.settings import User
from app.services import credits, expiries
from app.services.restock_catalog import CatalogProduct, CatalogSnapshot, apply_snapshot
from app.services.mostral_pos_access import provision_operator, provision_station
from app.services.mostral_pos_cash import assign_station, create_cash_register
result = {{}}
with SessionLocal() as db:
    register = create_cash_register(db, 'Cajón ficticio MOST-26')
    for name in ('Cristi', 'Kirchner'):
        station, token, _ = provision_station(db, name=name + ' virtual')
        assign_station(db, station, register)
        user, password = name.lower() + '-test26', token_urlsafe(20)
        permissions = ['sell', 'open_cash', 'close_cash', 'move_cash', 'read_credit', 'sell_on_account',
                       'collect_credit', 'bill_sale', 'void_sale', 'report_shortage', 'read_expiries']
        provision_operator(db, username=user, password=password, permissions=permissions)
        result[name] = [token, user, password]
    account = credits.save_customer(db, {{'entry_key': str(uuid4()), 'name': {CUSTOMER!r},
        'alias': 'Cuenta ficticia', 'phone': '', 'distinct_person': '1'}})
    result['account'] = account.id
    db.commit()
    apply_snapshot(db, CatalogSnapshot((CatalogProduct(str({dys['unit']}), 'Paquete de prueba'),)))
    actor = User(username='vencimientos-test26', role='operator', password_hash='!')
    db.add(actor)
    db.flush()
    expires = expiries.today() + timedelta(days=5)
    expiries.create(db, {{'request_key': str(uuid4()), 'expires_on': expires.isoformat(),
        'product_id': db.scalar(select(RestockProduct.id).where(RestockProduct.external_id == str({dys['unit']})))}}, actor.id)
    db.commit()
    result['expires'] = f'{{expires:%d/%m}}'
print(json.dumps(result))
""")
    return dys, arca


def seed_mp():
    event = {"id": "most26-aprobado", "resource": "sim:approved:300:most26"}
    first = loopback(ARCA_PORT, "/mp/webhook", event)
    second = loopback(ARCA_PORT, "/mp/webhook", event)
    assert first["event_id"] == second["event_id"]
    assert backend("arca", f"""
import json
from app.services.mp_inbox import MPInbox
service = MPInbox()
print(json.dumps([service.process_one({first['event_id']!r}), service.process_one({first['event_id']!r})]))
""") == [True, False]


def fiscal_worker(lost):
    return backend("arca", f"""
import json
from app.core.database import engine
from app.services.billing import BillingService
from app.services.fiscal_gateway import MockFiscalGateway
calls = []
class FakeFiscal(MockFiscalGateway):
    def emit(self, payload):
        calls.append('emit')
        result = super().emit(payload)
        if {lost!r}:
            raise TimeoutError('CAE de prueba confirmado y respuesta descartada')
        return result
    def lookup(self, payload):
        calls.append('lookup')
        return super().lookup(payload)
assert BillingService(engine, FakeFiscal).process_one_queued()
print(json.dumps(calls))
""")


def make_tls(directory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mostral POS prueba local")])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(hours=1))
                   .not_valid_after(now + timedelta(hours=1)).add_extension(x509.BasicConstraints(True, None), True)
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
                   .sign(key, hashes.SHA256()))
    cert, private = directory / "ca.pem", directory / "key.pem"
    der = certificate.public_bytes(serialization.Encoding.DER)
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, private)
    return cert, context, hashlib.sha256(der).hexdigest()


@contextmanager
def proxy(tls, port, *, dys=False):
    class Forward(BaseHTTPRequestHandler):
        def forward(self):
            if self.server.offline:
                self.close_connection = True
                return
            payload = self.rfile.read(int(self.headers.get("Content-Length", 0))) or None
            headers = {key: self.headers[key] for key in
                       ("Content-Type", "Accept", "If-None-Match", "Authorization", "X-Mostral-Station-Token")
                       if key in self.headers}
            if dys:
                headers.update({"Host": "dys-mostrador-internal", "X-Forwarded-Proto": "https"})
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as origin:
                origin.request(self.command, self.path, body=payload, headers=headers)
                with origin.getresponse() as response:
                    status, data = response.status, response.read()
                    forwarded = {name: response.getheader(name) for name in ("Content-Type", "ETag")}
            body = json.loads(payload) if payload and not any(part in self.path for part in ("/session", "/backups")) else None
            self.server.events.append((self.command, self.path, status, body))
            if self.server.lose == self.path and self.command in ("POST", "PUT") and status in (200, 201):
                self.server.lose = None
                self.close_connection = True
                return
            self.send_response(status)
            for name, value in forwarded.items():
                if value:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = forward

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Forward) as server:
        server.offline, server.lose, server.events = False, None, []
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def wait(root, check, caption="La ventana no completó la operación", seconds=10):
    until = monotonic() + seconds
    while not check():
        if monotonic() >= until:
            raise AssertionError(caption)
        root.update()
        sleep(0.02)


def modal(parent, cls, start, exercise):
    errors, ran = [], []

    def drive():
        try:
            dialog = next(child for child in parent.winfo_children() if isinstance(child, cls))
            try:
                exercise(dialog)
                ran.append(True)
            finally:
                if dialog.winfo_exists():
                    dialog.cancel() if hasattr(dialog, "cancel") else dialog.close()
        except Exception as error:
            errors.append(error)

    parent.after(85, drive)
    start()
    if errors:
        raise errors[0]
    assert ran, "No apareció el formulario previsto"


def run_app(profile, station, exercise):
    original = main_app.CounterWindow
    errors, completed = [], []

    def attach(root, catalog, **options):
        def callback():
            try:
                exercise(root, counter)
                completed.append(True)
            except Exception as error:
                errors.append(error)
            finally:
                root.destroy()

        counter = original(root, catalog, **options)
        root.report_callback_exception = lambda _kind, error, trace: errors.append(error.with_traceback(trace))
        root.after(250, callback)
        root.after(45_000, root.destroy)
        return counter

    with (
        patch.dict(os.environ, {"APPDATA": str(profile), "LOCALAPPDATA": str(profile)}),
        patch.object(main_app, "CounterWindow", attach),
        patch.object(main_app, "installation_root", return_value=None),
        patch.object(ui, "installed_version", return_value=None),
        patch.object(StationStore, "read", return_value=station),
        patch("mostrador.scale_panel.open_serial", side_effect=AssertionError("Se intentó acceder a un puerto físico")),
    ):
        assert main_app.main() == 0
    if errors:
        raise errors[0]
    assert completed, "Mostral se cerró antes de completar el escenario"
