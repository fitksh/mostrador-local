"""Two real Windows profiles, DYS publication, ARCA acknowledgements and simulated labels."""

import gc
import http.client
import json
import platform
import shutil
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from support import ARCA_PORT, DYS_PORT, READ_TOKEN, UNIT_CODE, backend, make_tls, modal, proxy, run_app, seed, wait
from run import cash_amount, pending_job, queue_record

from mostrador import sync
from mostrador.arca import ARCA_CA_FILENAME, Station
from mostrador.branding import profile_directory
from mostrador.catalog_reporting import CATALOG_STATUS_PATH
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.windows_print import PrintReceipt


PRICE_TOKEN = "P" * 43
PRICE_PATH = "/api/internal/v1/price-publications/"


def publish(product_id):
    backend("dys", f"""
import hashlib, json
from pathlib import Path
Path('/tmp/most27-price.sha256').write_text('arca-ficticio ' + hashlib.sha256({PRICE_TOKEN!r}.encode()).hexdigest() + chr(10))
print(json.dumps(True))
""")
    headers = {"Host": "dys-catalog-internal", "Authorization": f"Bearer {PRICE_TOKEN}",
               "Content-Type": "application/json"}
    with closing(http.client.HTTPConnection("127.0.0.1", DYS_PORT, timeout=5)) as connection:
        connection.request("GET", f"{PRICE_PATH}products/{product_id}/", headers=headers)
        with connection.getresponse() as response:
            assert response.status == 200, response.read()
            current = json.load(response)
        batch = {"batch_id": str(uuid4()), "operations": [{
            "operation_id": str(uuid4()), "product_id": product_id, "expected_price_ars": current["price_ars"],
            "expected_revision": current["revision"], "new_price_ars": 850,
        }]}
        connection.request("POST", PRICE_PATH, body=json.dumps(batch), headers=headers)
        with connection.getresponse() as response:
            assert response.status == 201, response.read()
            receipt = json.load(response)
    assert receipt["results"][0]["status"] == "applied"
    return receipt["catalog_revision"]


def reports(link):
    return [body for method, path, status, body in link.events
            if method == "PUT" and path == CATALOG_STATUS_PATH and status == 200]


def scan(cart):
    cart.query.set(UNIT_CODE)
    cart.submit_search()


class PriceCircuit:
    def __init__(self, directory, cert, fingerprints, identities, product_id, arca_links, dys_links):
        self.profiles = {name: directory / name for name in arca_links}
        self.identities = identities
        self.product_id = product_id
        self.arca = arca_links
        self.dys = dys_links
        self.stations = {name: Station.parse(name, f"https://127.0.0.1:{link.server_port}", identities[name][0])
                         for name, link in arca_links.items()}
        self.fingerprint = fingerprints
        self.printed = []
        for name, profile in self.profiles.items():
            folder = profile_directory(profile)
            data = folder / "datos"
            data.mkdir(parents=True)
            shutil.copy2(cert, data / sync.CA_FILENAME)
            shutil.copy2(cert, folder / ARCA_CA_FILENAME)
            if name == "Cristi":
                (folder / "etiquetas.json").write_text('{"encargado":true}', encoding="utf-8")

    def run(self, name, exercise):
        def login(root, app):
            panel = app.arca
            pending_job(root, panel)
            panel.login(*self.identities[name][1:])
            pending_job(root, panel)
            assert panel.online_session, panel.summary.get()
            exercise(root, app)
            wait(root, lambda: panel.catalog_report_job is None or not panel.catalog_report_job.empty())

        with patch.multiple(sync, HOST="127.0.0.1", PORT=self.dys[name].server_port, CA_SHA256=self.fingerprint,
                            read_bearer=lambda: READ_TOKEN):
            run_app(self.profiles[name], self.stations[name], login)
        gc.collect()

    @staticmethod
    def update(root, app):
        app.sync_button.invoke()
        wait(root, lambda: app.sync_job is None)

    def baseline(self, name, *, open_shift=False):
        def exercise(root, app):
            self.update(root, app)
            self.old_revision = app.catalog.revision().revision
            assert app.catalog.sale_product(self.product_id)["price_ars"] == 700
            wait(root, lambda: any(row["catalog_revision"] == self.old_revision for row in reports(self.arca[name])))
            app.open_cart()
            cart = app.cart_window
            if open_shift:
                app.arca.open_cash()
                cash = app.arca.cash_window
                pending_job(root, app.arca)
                cash_amount(root, cash, "open", "1000")
                assert app.arca.selected_shift is not None, cash.message.get()
                cash.withdraw()
                scan(cart)

                def pay(dialog):
                    dialog.received.set("700")
                    dialog.confirm_button.invoke()
                    self.sale_id = dialog.result.operation_id

                modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)
                wait(root, lambda: queue_record(app.arca, self.sale_id)[0] == "confirmed")
            scan(cart)
            assert cart.cart.total == 700
            if not open_shift:
                cart.pause_button.invoke()
                assert cart.cart.store.paused()[0].total == 700
        self.run(name, exercise)

    def apply_owner(self, root, app):
        self.arca["Cristi"].lose = CATALOG_STATUS_PATH
        self.update(root, app)
        assert app.catalog.revision().revision == self.new_revision
        app.open_cart()
        cart = app.cart_window
        scan(cart)
        assert [line.reference_price for line in cart.cart.lines] == [700, 850]
        assert [line.product.catalog_revision for line in cart.cart.lines] == [self.old_revision, self.new_revision]
        with closing(app.draft_store.connect()) as db:
            sale, = db.execute("SELECT snapshot FROM local_sale WHERE operation_id = ?", (self.sale_id,)).fetchone()
        assert json.loads(sale)["lines"][0]["reference_price"] == "700.00"
        wait(root, lambda: self.arca["Cristi"].lose is None)
        self.first_report = reports(self.arca["Cristi"])[-1]
        assert self.first_report["catalog_revision"] == self.new_revision and self.first_report["pending_labels"] == 1
        print("Cristi aplicó $850: venta y renglón previos $700, nuevo renglón $850, una etiqueta por imprimir.", flush=True)

    def offline_peer(self, root, app):
        self.update(root, app)
        assert app.sync_failed and app.catalog.revision().revision == self.old_revision
        assert app.catalog.sale_product(self.product_id)["price_ars"] == 700
        assert reports(self.arca["Kirchner"])[-1]["catalog_revision"] == self.old_revision

    def reconnect_peer(self, root, app):
        self.update(root, app)
        assert app.catalog.revision().revision == self.new_revision
        assert app.catalog.sale_product(self.product_id)["price_ars"] == 850
        assert app.draft_store.paused()[0].total == 700
        assert not app.catalog.labels_enabled() and not app.catalog.labels()
        wait(root, lambda: reports(self.arca["Kirchner"])[-1]["catalog_revision"] == self.new_revision)
        assert reports(self.arca["Kirchner"])[-1]["pending_labels"] == 0
        print("Kirchner conservó $700 sin DYS, al reconectar aplicó $850 sin duplicar la cola y mantuvo el pedido pausado.",
              flush=True)

    def print_owner(self, root, app):
        link = self.arca["Cristi"]
        wait(root, lambda: reports(link).count(self.first_report) == 2, "Faltó el reenvío idéntico")
        app.open_labels()
        labels = app.labels
        assert len(labels.batch) == 1

        def printer(rows, *_size, **_connection):
            self.printed.extend((row["id"], row["price_ars"], row["copies"]) for row in rows)
            return PrintReceipt("NIIMBOT simulada", (27,))

        with patch("mostrador.labels.print_label_batch", side_effect=printer):
            labels.print_button.invoke()
            wait(root, lambda: labels.print_job is None)
        assert not labels.batch and self.printed == [(self.product_id, 850, 1)]
        wait(root, lambda: reports(link)[-1]["pending_labels"] == 0)
        assert reports(link)[-1]["applied_at"] == self.first_report["applied_at"]

    def owner_restart(self, root, app):
        self.update(root, app)
        assert any(method == "GET" and status == 304 for method, _, status, _ in self.dys["Cristi"].events)
        app.open_labels()
        assert not app.labels.batch and app.labels.print_button.instate(["disabled"])
        assert len(self.printed) == 1

    def verify_server(self):
        latest = backend("arca", """
import json
from app.core.database import SessionLocal
from app.models.mostral_pos import PosCatalogStatus, PosStation
with SessionLocal() as db:
    rows = db.query(PosStation.name, PosCatalogStatus).join(PosCatalogStatus).all()
    print(json.dumps({name: [row.catalog_revision, row.pending_labels, row.pending_sales] for name, row in rows}))
""")
        assert latest == {f"{name} virtual": [self.new_revision, 0, 0] for name in self.profiles}, latest
        print(f"ARCA guardó {self.new_revision} en ambos puestos. Reintento idéntico y 304 verificados. "
              "Una tanda simulada; cola vacía tras reiniciar.", flush=True)


def main():
    assert platform.node().lower() == "techpaez"
    catalog_ids, identities = seed()
    with TemporaryDirectory(prefix="most-27-") as work:
        directory = Path(work)
        cert, tls, fingerprint = make_tls(directory)
        with (proxy(tls, ARCA_PORT) as left, proxy(tls, ARCA_PORT) as right,
              proxy(tls, DYS_PORT, dys=True) as dys_left, proxy(tls, DYS_PORT, dys=True) as dys_right,
              patch("tkinter.messagebox.askokcancel", return_value=True)):
            circuit = PriceCircuit(directory, cert, fingerprint, identities, catalog_ids["unit"],
                                   {"Cristi": left, "Kirchner": right}, {"Cristi": dys_left, "Kirchner": dys_right})
            circuit.baseline("Cristi", open_shift=True)
            circuit.baseline("Kirchner")
            dys_right.offline = True
            circuit.new_revision = publish(catalog_ids["unit"])
            circuit.run("Cristi", circuit.apply_owner)
            circuit.run("Kirchner", circuit.offline_peer)
            dys_right.offline = False
            circuit.run("Kirchner", circuit.reconnect_peer)
            circuit.run("Cristi", circuit.print_owner)
            circuit.run("Cristi", circuit.owner_restart)
            circuit.verify_server()


if __name__ == "__main__":
    main()
