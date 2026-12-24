"""Tk controls for choosing an ARCA station and operator; the drawer's open cash shift applies by itself."""

import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic
from tkinter import messagebox, ttk

from mostrador.connection_ui import CONNECTED, reconnect_button
from mostrador.window_placement import center_window
from mostrador.arca import ARCA_CA_FILENAME, ArcaClient, ArcaError, ArcaProblem, Station, StationStore
from mostrador.cart import CartError
from mostrador.cash import CashStore
from mostrador.supplier_payments import PaymentQueue
from mostrador.cash_panel import CashWindow
from mostrador.checkout import SaleContext
from mostrador.credit_accounts import CreditAccounts
from mostrador.credit_checkout import COLLECT_CREDIT, SELL_ON_ACCOUNT, CreditCheckout, CreditResult
from mostrador.credentials import CredentialError
from mostrador.entry_dialog import EntryDialog
from mostrador.fiados import CREATE_CUSTOMER, READ_CREDIT, FiadosClient
from mostrador.fiados_panel import FiadosWindow
from mostrador.operations_backup import BA, remember_session
from mostrador.station_notices import queues, queue_text
from mostrador.sale_billing_panel import BillingWindow
from mostrador.sale_history_panel import HistoryWindow
from mostrador.sale_sync import NETWORK_DOWN, REVIEW_MESSAGES, sync_next

CHECK_INTERVAL_MS = 30_000
SALES_INTERVAL_MS = 1500
CATALOG_CHECK_SECONDS = 5
NO_SHIFT = "El cajón no tiene un turno abierto. Abrilo en Caja → Abrir turno antes de cobrar."


class ArcaPanel(ttk.Frame):
    def __init__(self, parent, profile_directory, *, store=None, outbox=None, catalog_reporter=None):
        super().__init__(parent)
        self.store = StationStore() if store is None else store
        self.ca_path = profile_directory / ARCA_CA_FILENAME
        self.client = None
        self.session = None
        self.verified = False
        self.offline = False
        self.logout_pending = False
        self.checked_at = None
        self.tls_failed = False
        self.clock_skew = 0
        self.queue_notice = ""
        self.connection = "Sin puesto configurado."
        self.session_notice = "Sin sesión"
        self.job = self.poll_timer = self.check_timer = None
        self.outbox = outbox
        self.catalog_reporter = catalog_reporter
        self.catalog_report_job = None
        self.next_payment_check = 0
        self.next_catalog_check = 0
        self.catalog_report_notice = ""
        self.sales_timer = None
        self.dialog = None
        self.fiados = None
        self.credit_windows = set()
        self.next_credit_refresh = 0
        self.next_credit_retry = 0
        self.credit_notice = ""
        self.cash_window = None
        self.billing_window = None
        self.history_window = None
        self.intake_window = None
        self.editing = False

        self.summary = tk.StringVar(self)
        self.detail = tk.StringVar(self)
        self.sales_status = tk.StringVar(self)
        session_bar = ttk.Frame(self)
        session_bar.pack(fill="x")
        ttk.Label(session_bar, textvariable=self.summary, wraplength=450).pack(side="left")
        ttk.Button(session_bar, text="Sesión ARCA…", command=self.open_controls).pack(side="right")
        ttk.Button(session_bar, text="Caja…", command=self.open_cash).pack(side="right", padx=(0, 6))
        ttk.Button(session_bar, text="Fiados…", command=self.open_fiados).pack(side="right", padx=(0, 6))
        sales_bar = ttk.Frame(self)
        sales_bar.pack(fill="x")
        ttk.Label(sales_bar, textvariable=self.sales_status, wraplength=450).pack(side="left")
        ttk.Button(sales_bar, text="Envío de ventas…", command=self.open_sales).pack(side="right")
        ttk.Button(sales_bar, text="Pagos y facturas…", command=self.open_billing).pack(side="right", padx=(0, 6))
        ttk.Button(sales_bar, text="Historial…", command=self.open_history).pack(side="right", padx=(0, 6))
        self.bind("<Destroy>", self.stop)

        try:
            station = self.store.read()
        except CredentialError as error:
            self.connection = str(error)
        else:
            if station is not None:
                self.client = ArcaClient(station, self.ca_path)
                self.connection = "Pendiente de revisión."
        self.render()
        self.check_timer = self.after_idle(self.scheduled_check)
        self.sales_timer = self.after_idle(self.scheduled_sales)

    @property
    def online_session(self):
        if self.verified and self.session and self.session.info.expires_at > datetime.now(timezone.utc):
            return self.session
        return None

    @property
    def selected_shift(self):
        # ARCA admite un solo turno abierto por cajón: el puesto usa ese, se haya abierto acá o en otro puesto.
        session = self.online_session
        return session.info.active_cash_shift if session else None

    @property
    def credit_checkout(self):
        return CreditCheckout(self.outbox.drafts) if self.outbox is not None else None

    @property
    def cash_store(self):
        return CashStore(self.outbox.drafts) if self.outbox is not None else None

    @property
    def credit_session(self):
        if self.offline and self.session and not self.logout_pending:
            now = datetime.now(timezone.utc)
            grant = self.session.info.offline_cash
            if grant and grant.valid_at(now) and self.session.info.expires_at > now:
                return self.session
        return self.online_session

    @property
    def accounts(self):
        session = self.credit_session
        if self.outbox and self.client and session and READ_CREDIT in session.info.permissions:
            return CreditAccounts(self.outbox.drafts, self.client.station.origin, session)
        return None

    def reload_accounts(self):
        for window in tuple(self.credit_windows):
            window.reload_accounts()

    def sync_credit(self, *, force=False):
        if force:
            self.next_credit_refresh = 0
        session, client = self.online_session, self.client
        if (self.job is not None or self.editing or not session or not client or not self.outbox
                or READ_CREDIT not in session.info.permissions):
            return
        accounts, checkout = self.accounts, self.credit_checkout
        now = monotonic()
        creation = operation = None
        if now >= self.next_credit_retry:
            try:
                if CREATE_CUSTOMER in session.info.permissions:
                    creation = accounts.next_creation()
                operation = checkout.next_offline(client.station.origin, session)
            except sqlite3.Error:
                self.credit_notice = "No se pudo leer la cola de Fiados."
                return
        refresh = now >= self.next_credit_refresh
        if not (refresh or creation or operation):
            return
        # Enviar primero la cola, sin descargar todas las páginas por cada venta.
        if refresh and not (creation or operation):
            self.next_credit_refresh = now + 180
        self.next_credit_retry = now + 5

        def sync():
            api = FiadosClient(client, session)
            if creation:
                try:
                    identifier = accounts.register(api, creation)
                except ArcaError:
                    accounts.defer_creation(creation)
                    raise
                if identifier is None:
                    return f"Alta para revisar · {creation['operation_id']}. Consultá Envío de ventas."
            elif operation:
                result = checkout.deliver(client, session, operation)
                if result.problem:
                    raise ArcaError(result.problem)
                if result.state in ("pending", "review"):
                    return result.message
            if refresh and not (creation or operation) and not accounts.refresh(api):
                return "Hay operaciones sin confirmar. Se conservan los saldos afectados."
            return ""

        def finished(notice):
            self.credit_notice = notice
            if not notice:
                self.next_credit_retry = 0
                if operation or creation:
                    self.next_credit_refresh = 0
            self.reload_accounts()

        def failed(problem):
            self.credit_notice = problem.value
            self.next_credit_refresh = monotonic() + 30
            if problem in NETWORK_DOWN or problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE):
                self.connection_lost(problem)
            self.reload_accounts()

        self.start(sync, finished, reject=failed, update_connection=False)

    def run_credit(self, permission, *, pending=None, account=None, stage=None, accept, reject):
        session, client = self.credit_session, self.client
        shift = session.info.active_cash_shift if session else None
        checkout = self.credit_checkout
        if session is None or client is None:
            reject("Verificá la conexión con ARCA antes de operar con Fiados.")
            return
        if self.job is not None:
            reject("Hay una consulta en curso. Volvé a intentar en unos segundos.")
            return
        if checkout is None:
            reject("No se pudo abrir la base operativa del puesto.")
            return
        if pending is None and shift is None:
            reject(NO_SHIFT)
            return

        if self.offline:
            if pending:
                reject("Volvé a conectarte para consultar la confirmación.")
                return
            if not {READ_CREDIT, permission} <= session.info.permissions:
                reject("El operador no tiene permiso para esta operación.")
                return
            try:
                if permission == SELL_ON_ACCOUNT:
                    self.sale_context()
                people, _, _ = self.accounts.read()
                fresh = people.get(account.customer_id)
                if not fresh or fresh != account:
                    reject("Cambió la cuenta. Volvé a elegirla para confirmar el saldo.")
                    return
                saved = stage(checkout, client.station.origin, session, shift, fresh)
            except (CartError, sqlite3.Error) as error:
                reject(str(error))
                return
            self.reload_accounts()
            accept(CreditResult("queued", "Guardado sin conexión · Pendiente de envío a ARCA.",
                                sale=saved if permission == SELL_ON_ACCOUNT else None))
            return
        if account and isinstance(account.customer_id, str):
            self.sync_credit(force=True)
            reject("El alta todavía está pendiente. Volvé a elegir la cuenta cuando se sincronice.")
            return

        def run():
            updated = client.refresh(session)
            permissions = updated.info.permissions
            required = {READ_CREDIT, permission}
            if permission == SELL_ON_ACCOUNT:
                required.add("sell")
            current_shift = updated.info.active_cash_shift
            if not required <= permissions:
                return updated, CreditResult("rejected", "El operador no tiene permiso para esta operación de Fiados.")
            if pending is None and (current_shift is None or current_shift.shift_id != shift.shift_id):
                return updated, CreditResult("rejected", "Cambió el turno de caja. Revisá el saldo y confirmá de nuevo.")
            try:
                operation = pending
                if operation is None:
                    fresh = FiadosClient(client, updated).account(account.customer_id)
                    if fresh != account:
                        return updated, CreditResult("changed", "La cuenta cambió. Revisá el saldo y confirmá de nuevo.", fresh)
                    operation = stage(checkout, client.station.origin, updated, current_shift, fresh)
                return updated, checkout.deliver(client, updated, operation)
            except CartError as error:
                return updated, CreditResult("rejected", str(error))
            except sqlite3.Error:
                return updated, CreditResult("pending", "Revisá la operación guardada antes de volver a cobrar.")

        def finished(outcome):
            updated, result = outcome
            self.accept_session(updated)
            if result.problem in NETWORK_DOWN or result.problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE):
                self.connection_lost(result.problem)
            self.refresh_sales_status()
            self.next_credit_refresh = 0
            self.reload_accounts()
            accept(result)

        self.start(run, finished, reject=lambda problem: reject(problem.value))

    def sale_context(self):
        session = self.session
        now = datetime.now(timezone.utc)
        if session is None or self.logout_pending or session.info.expires_at <= now:
            raise CartError("Ingresá un operador en ARCA para cobrar.")
        info = session.info
        if "sell" not in info.permissions:
            raise CartError("El operador no tiene permiso para vender.")
        shift = info.active_cash_shift
        if shift is None or info.cash_register_id is None:
            raise CartError(NO_SHIFT)
        if self.cash_store is not None:
            try:
                self.cash_store.check_unpaused(info.station_id, shift.shift_id)
            except sqlite3.Error:
                raise CartError("No se pudo verificar el estado local del turno. Revisá Caja.") from None
        grant = info.offline_cash
        if not self.verified and (not self.offline or grant is None or not grant.valid_at(now)):
            raise CartError("Verificá ARCA. La autorización para cobrar efectivo sin conexión no está vigente.")
        return SaleContext(info.station_id, info.operator_id, shift.shift_id, info.cash_register_id,
                           shift.business_date, grant, offline=not self.verified)

    def verify_electronic(self, accept, reject):
        session = self.online_session
        if session is None or self.client is None:
            reject("Verificá la conexión con ARCA para operar con pagos electrónicos.")
        elif self.job is not None:
            reject("Hay una consulta en curso. Volvé a intentar en unos segundos.")
        else:
            client = self.client

            def verified(updated):
                self.accept_session(updated)
                if self.online_session is None:
                    reject("La sesión venció. Volvé a ingresar en ARCA.")
                else:
                    accept()

            self.start(lambda: client.refresh(session), verified, reject=lambda problem: reject(problem.value))

    def refresh_sales_status(self):
        if self.outbox is None:
            self.sales_status.set("Envío de ventas · Base operativa no disponible.")
            return
        try:
            current = str(self.session.info.operator_id) if self.session else None
            self.queue_notice = queue_text(queues(self.outbox.drafts), current)
            stations = self.outbox.stations()
            accounts = self.accounts
            credits = accounts.queue() if accounts else []
        except sqlite3.Error:
            self.sales_status.set("Envío de ventas · No se pudo consultar la cola.")
            return
        pending = sum(station.pending for station in stations) + sum(reason is None for _, reason in credits)
        review = sum(station.review for station in stations) + sum(reason is not None for _, reason in credits)
        last = max((station.last_confirmation for station in stations if station.last_confirmation), default=None)
        self.sales_status.set(f"Envío de ventas · Pendientes {pending} · Para revisar {review}"
                              f" · Última confirmación {_local_confirmation(last)}")

    def open_sales(self):
        text = [self.sales_status.get()]
        if self.outbox is not None:
            try:
                accounts = self.accounts
                if accounts:
                    for identifier, reason in accounts.queue(details=True):
                        text.append(f"Fiados · {identifier}\n{reason}")
                for station in self.outbox.stations():
                    text.append(f"Puesto {station.station_id}\nPendientes {station.pending} · "
                                f"Para revisar {station.review} · {_local_confirmation(station.last_confirmation)}")
                for station_id, operation_id, problem in self.outbox.problems(limit=10):
                    notice = REVIEW_MESSAGES.get(problem)
                    if notice is None and problem in ArcaProblem.__members__:
                        notice = f"Pendiente de reintento. {ArcaProblem[problem].value}"
                    if notice:
                        text.append(f"Venta {operation_id} · Puesto {station_id[:8]}\n{notice}")
            except sqlite3.Error:
                text.append("No se pudo leer el detalle de la cola.")
        messagebox.showinfo("Envío de ventas", "\n\n".join(text), parent=self)

    def scheduled_sales(self):
        self.refresh_sales_status()
        session, client = self.online_session, self.client
        self.check_catalog_report(client, session)
        self.sync_credit()
        if (self.job is None and not self.editing and self.outbox and session and client and not self.logout_pending):
            payments = PaymentQueue(self.outbox.drafts, client.station.origin, session.info)
            try:
                if payments.due():
                    self.start(lambda: payments.deliver(client, session), self.payment_finished)
                elif monotonic() >= self.next_payment_check:
                    self.next_payment_check = monotonic() + 120
                    self.start(lambda: payments.refresh(client, session), update_connection=False)
            except sqlite3.Error:
                pass
        if (self.job is None and not self.editing and self.outbox is not None and client is not None
                and session is not None and "sell" in session.info.permissions):
            try:
                due = self.outbox.has_due(session.info)
            except sqlite3.Error:
                due = False
            if due:
                self.start(lambda: sync_next(self.outbox, client, session), self.sales_finished,
                           update_connection=False)
        self.sales_timer = self.after(SALES_INTERVAL_MS, self.scheduled_sales)

    def payment_finished(self, _):
        if self.cash_window and self.cash_window.state() != "withdrawn":
            self.cash_window.refresh()

    def sales_finished(self, problem):
        if problem in NETWORK_DOWN or problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE):
            self.connection_lost(problem)
        self.refresh_sales_status()

    def check_catalog_report(self, client, session):
        if self.catalog_reporter is None:
            return
        if self.catalog_report_job is not None:
            try:
                station, problem = self.catalog_report_job.get_nowait()
            except Empty:
                return
            self.catalog_report_job = None
            if session is not None and station == session.info.station_id:
                self.catalog_report_notice = (f"\nRevisión de catálogo pendiente de informar. {problem.value}"
                                              if problem else "")
                self.render()
        if (client is None or session is None or self.logout_pending or "sell" not in session.info.permissions
                or monotonic() < self.next_catalog_check):
            return
        result = self.catalog_report_job = SimpleQueue()
        self.next_catalog_check = monotonic() + CATALOG_CHECK_SECONDS

        def send():
            problem = None
            try:
                self.catalog_reporter.send(client, session)
            except ArcaError as error:
                problem = error.problem
            except (sqlite3.Error, ValueError):
                problem = ArcaProblem.RESPONSE
            finally:
                result.put((session.info.station_id, problem))

        Thread(target=send, name="mostral-catalogo-arca", daemon=True).start()

    def open_controls(self):
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        self.dialog = dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title("Sesión de Mostral en ARCA DyS")
        dialog.transient(self.winfo_toplevel())
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.detail, justify="left", wraplength=480).pack(anchor="w")
        actions = ttk.Frame(frame)
        actions.pack(anchor="w", pady=(12, 0))
        controls = (
            (None, self.check), ("Configurar puesto…", self.configure_station),
            ("Ingresar operador…", self.enter_operator), ("Cerrar sesión", self.logout),
        )
        self.buttons = []
        for index, (text, command) in enumerate(controls):
            button = reconnect_button(actions, command) if text is None else ttk.Button(actions, text=text, command=command)
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=3)
            self.buttons.append(button)
        self.render()
        center_window(dialog)
        dialog.deiconify()

    def open_fiados(self):
        if self.fiados is None:
            self.fiados = FiadosWindow(self)
        self.fiados.show()

    def open_cash(self):
        if self.cash_window is None:
            self.cash_window = CashWindow(self)
        self.cash_window.show()

    def open_billing(self):
        if self.billing_window is None:
            self.billing_window = BillingWindow(self)
        self.billing_window.show()

    def open_history(self):
        if self.history_window is None:
            self.history_window = HistoryWindow(self)
        self.history_window.show()

    def refresh_fiados(self, account):
        if account and self.fiados and self.fiados.customer_id == account.customer_id:
            self.fiados.refresh()

    def configure_station(self):
        if self.job is not None or self.session is not None:
            return
        station = self.client.station if self.client else None
        fields = (("Nombre del puesto", station.label if station else "", False),
                  ("Dirección HTTPS privada", station.origin if station else "", False),
                  ("Token del puesto", "", True))
        self.editing = True
        try:
            chosen = EntryDialog(self.dialog, "Configurar puesto de ARCA", fields, Station.parse).result
        finally:
            self.editing = False
        if chosen is None:
            return
        try:
            self.store.write(chosen)
        except CredentialError as error:
            messagebox.showerror("Puesto de ARCA", str(error), parent=self.dialog)
            return
        self.client = ArcaClient(chosen, self.ca_path)
        self.checked_at = None
        self.connection = "Pendiente de revisión."
        self.session_notice = "Sin sesión"
        self.check()

    def enter_operator(self):
        if self.job is not None or self.session is not None or self.client is None:
            return
        fields = (("Usuario de ARCA", "", False), ("Contraseña", "", True))
        self.editing = True
        try:
            credentials = EntryDialog(self.dialog, "Ingresar operador", fields, _login_fields).result
        finally:
            self.editing = False
        if credentials is not None:
            self.login(*credentials)

    def login(self, operator, password):
        if self.job is None and self.session is None and self.client is not None:
            client = self.client
            self.start(lambda: client.login(operator, password), self.accept_session)

    def check(self):
        if self.editing or self.job is not None or self.client is None:
            return
        if self.session is not None and self.session.info.expires_at <= datetime.now(timezone.utc):
            self.clear_session("Sesión vencida. Volvé a ingresar.")
        if self.logout_pending:
            self.logout()
        elif self.session is not None:
            client, session = self.client, self.session
            self.start(lambda: client.refresh(session), self.accept_session)
        else:
            self.start(self.client.check)

    def logout(self):
        if self.job is not None or self.session is None:
            return
        if not self.logout_pending and self.outbox:
            try:
                key = str(self.session.info.operator_id)
                items = [row for row in queues(self.outbox.drafts) if row[0] == key]
            except sqlite3.Error:
                messagebox.showerror("Cerrar sesión", "No se pudo revisar la cola del operador.", parent=self.dialog)
                return
            if items and not messagebox.askyesno("Cambiar operador",
                    queue_text(items, key) + "\nVolvé a ingresar con este operador para completar los envíos."
                    "\n¿Querés cerrar la sesión igual?", parent=self.dialog, default=messagebox.NO):
                return
        self.logout_pending = True
        self.verified = False
        self.offline = False
        client, session = self.client, self.session
        self.start(lambda: client.logout(session), lambda _: self.clear_session("Sesión cerrada."))

    def clear_session(self, notice):
        self.session = None
        self.catalog_report_notice = ""
        self.session_notice = notice
        self.verified = self.logout_pending = self.offline = False

    def accept_session(self, session):
        if session.info.expires_at <= datetime.now(timezone.utc):
            self.clear_session("Sesión vencida. Volvé a ingresar.")
            return
        if self.outbox:
            try:
                remember_session(self.outbox.drafts, session)
            except (sqlite3.Error, OSError, ValueError):
                self.clear_session("No se pudo verificar la base operativa. Revisá el puesto y la numeración.")
                return
        if session.info.server_time:
            self.clock_skew = (datetime.now(timezone.utc) - session.info.server_time).total_seconds()
        if not self.verified or self.session is None or self.session.token != session.token:
            self.next_credit_refresh = self.next_credit_retry = 0
            self.credit_notice = ""
            self.next_payment_check = 0
        self.session = session
        self.tls_failed = False
        self.verified = True
        self.offline = False

    def start(self, operation, accept=None, *, reject=None, update_connection=True):
        result = self.job = SimpleQueue()

        def run():
            try:
                outcome = operation()
            except ArcaError as error:
                result.put((None, error.problem))
            except Exception:
                result.put((None, ArcaProblem.RESPONSE))
            else:
                result.put((outcome, None))

        Thread(target=run, name="mostral-arca", daemon=True).start()
        self.poll_timer = self.after(75, self.poll, accept, reject, update_connection)
        self.render()

    def poll(self, accept, reject, update_connection):
        self.poll_timer = None
        try:
            outcome, problem = self.job.get_nowait()
        except Empty:
            self.poll_timer = self.after(75, self.poll, accept, reject, update_connection)
            return
        self.job = None
        if update_connection:
            self.checked_at = datetime.now(BA)
        if problem is None:
            if update_connection:
                self.connection = CONNECTED
            if accept is not None:
                accept(outcome)
        elif update_connection and (reject is None or problem not in (
            ArcaProblem.FORBIDDEN, ArcaProblem.INVALID_REQUEST,
            ArcaProblem.CUSTOMER_CONFLICT, ArcaProblem.CUSTOMER_NOT_FOUND,
        )):
            if problem is ArcaProblem.AUTH and self.session is None and accept is not None:
                self.session_notice = "Ingreso rechazado. Revisá el puesto y el operador."
            self.connection_lost(problem)
        if problem is not None and reject is not None:
            reject(problem)
        self.render()

    def connection_lost(self, problem):
        if problem is ArcaProblem.CERTIFICATE:
            self.tls_failed = True
        if getattr(self, "tls_failed", False) and problem in (*NETWORK_DOWN, ArcaProblem.SESSION_DOWN):
            problem = ArcaProblem.CERTIFICATE
        self.connection = problem.value
        self.verified = False
        self.offline = problem in NETWORK_DOWN or problem is ArcaProblem.SESSION_DOWN
        if problem is ArcaProblem.AUTH:
            if self.logout_pending:
                self.clear_session("Sesión sin acceso en ARCA.")
            elif self.session is not None:
                self.clear_session("Sesión vencida o revocada. Volvé a ingresar.")

    def scheduled_check(self):
        self.check()
        self.check_timer = self.after(CHECK_INTERVAL_MS, self.scheduled_check)

    def stop(self, event):
        if event.widget is self:
            for timer in (self.check_timer, self.poll_timer, self.sales_timer):
                if timer is not None:
                    self.after_cancel(timer)

    def render(self):
        checked = f" · revisión {self.checked_at:%d/%m %H:%M:%S}" if self.checked_at else ""
        checking = " · consultando…" if self.job is not None else ""
        session = self.online_session
        if self.logout_pending:
            session_status = "Cierre pendiente de confirmar"
        elif session is not None:
            session_status = f"Operador {session.operator}"
        elif self.offline and self.session is not None:
            try:
                self.sale_context()
            except CartError:
                session_status = "Sesión sin verificar"
            else:
                session_status = f"Operador {self.session.operator} · Operación sin conexión habilitada"
        elif self.session is not None:
            session_status = "Sesión sin verificar"
        else:
            session_status = self.session_notice
        shift = session.info.active_cash_shift if session else None
        shift_status = ""
        if session:
            if shift is None:
                shift_status = " · Sin turno de caja disponible"
            else:
                shift_status = f" · Turno en uso {shift.business_date:%d/%m}"
        connection = self.connection if self.connection == CONNECTED else f"ArcaDyS · {self.connection}"
        self.summary.set(f"{connection}{checked}{checking}\n{session_status}{shift_status}")
        station = self.client.station if self.client else None
        detail = f"Puesto: {station.label}\nServidor: {station.origin}\n" if station else ""
        if session:
            detail += f"Puesto verificado: {session.info.station_id}\n"
            if session.info.cash_register_id:
                detail += f"Cajón: {session.info.cash_register_id}\n"
            detail += f"Vencimiento de sesión: {session.info.expires_at.astimezone(BA):%d/%m/%Y %H:%M}\n"
        if shift:
            detail += f"Turno: {shift.shift_id}\nApertura: {shift.opened_at.astimezone(BA):%d/%m/%Y %H:%M}\n"
        self.detail.set(detail + self.summary.get() + self.catalog_report_notice)
        for window in tuple(self.credit_windows):
            window.render()
        if self.cash_window is not None and self.cash_window.state() != "withdrawn":
            self.cash_window.render()
        if self.billing_window is not None and self.billing_window.state() != "withdrawn":
            self.billing_window.render()
        if self.history_window is not None and self.history_window.state() != "withdrawn":
            self.history_window.render()
        if self.intake_window is not None and self.intake_window.state() != "withdrawn":
            self.intake_window.render()
        if self.dialog is not None and self.dialog.winfo_exists():
            ready = self.job is None
            for button, enabled in zip(self.buttons, (
                ready and station is not None, ready and self.session is None,
                ready and station is not None and self.session is None, ready and self.session is not None,
            )):
                button.state(["!disabled" if enabled else "disabled"])


def _login_fields(operator, password):
    operator = operator.strip()
    if not 1 <= len(operator) <= 80 or not operator.isprintable() or not 1 <= len(password) <= 1024:
        raise CredentialError("Revisá el usuario y la contraseña del operador.")
    return operator, password


def _local_confirmation(value):
    return datetime.fromisoformat(value).astimezone(BA).strftime("%d/%m %H:%M:%S") if value else "—"
