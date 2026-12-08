"""Tk controls for choosing an ARCA station, operator and active cash shift."""

import tkinter as tk
from datetime import datetime, timezone
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import messagebox, ttk

from mostrador.arca import ARCA_CA_FILENAME, ArcaClient, ArcaError, ArcaProblem, Station, StationStore
from mostrador.cart import CartError
from mostrador.checkout import SaleContext
from mostrador.credentials import CredentialError
from mostrador.entry_dialog import EntryDialog
from mostrador.fiados_panel import FiadosWindow

CHECK_INTERVAL_MS = 30_000


class ArcaPanel(ttk.Frame):
    def __init__(self, parent, profile_directory, *, store=None):
        super().__init__(parent)
        self.store = StationStore() if store is None else store
        self.ca_path = profile_directory / ARCA_CA_FILENAME
        self.client = None
        self.session = None
        self.selected_shift_id = None
        self.verified = False
        self.logout_pending = False
        self.checked_at = None
        self.connection = "Sin puesto configurado."
        self.session_notice = "Sin sesión"
        self.job = self.poll_timer = self.check_timer = None
        self.dialog = None
        self.fiados = None
        self.editing = False

        self.summary = tk.StringVar(self)
        self.detail = tk.StringVar(self)
        ttk.Label(self, textvariable=self.summary, wraplength=500).pack(side="left")
        ttk.Button(self, text="Sesión ARCA…", command=self.open_controls).pack(side="right")
        ttk.Button(self, text="Fiados…", command=self.open_fiados).pack(side="right", padx=(0, 6))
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

    @property
    def online_session(self):
        if self.verified and self.session and self.session.info.expires_at > datetime.now(timezone.utc):
            return self.session
        return None

    @property
    def selected_shift(self):
        session = self.online_session
        shift = session.info.active_cash_shift if session else None
        return shift if shift and shift.shift_id == self.selected_shift_id else None

    def sale_context(self):
        session = self.online_session
        if session is None or self.logout_pending:
            raise CartError("Ingresá un operador con sesión ARCA verificada para cobrar.")
        info = session.info
        if "sell" not in info.permissions:
            raise CartError("El operador no tiene permiso para vender.")
        shift = self.selected_shift
        if shift is None or info.cash_register_id is None:
            raise CartError("Elegí Usar turno vigente en Sesión ARCA antes de cobrar.")
        return SaleContext(info.station_id, info.operator_id, shift.shift_id, info.cash_register_id, shift.business_date)

    def open_controls(self):
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        self.dialog = dialog = tk.Toplevel(self)
        dialog.title("Sesión de Mostral en ARCA DyS")
        dialog.transient(self.winfo_toplevel())
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.detail, justify="left", wraplength=480).pack(anchor="w")
        actions = ttk.Frame(frame)
        actions.pack(anchor="w", pady=(12, 0))
        controls = (
            ("Revisar ARCA", self.check), ("Configurar puesto…", self.configure_station),
            ("Ingresar operador…", self.enter_operator), ("Cerrar sesión", self.logout),
            ("Usar turno vigente", self.use_shift),
        )
        self.buttons = []
        for index, (text, command) in enumerate(controls):
            button = ttk.Button(actions, text=text, command=command)
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=3)
            self.buttons.append(button)
        self.render()

    def open_fiados(self):
        if self.fiados is None:
            self.fiados = FiadosWindow(self)
        self.fiados.show()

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
        self.logout_pending = True
        self.verified = False
        self.selected_shift_id = None
        client, session = self.client, self.session
        self.start(lambda: client.logout(session), lambda _: self.clear_session("Sesión cerrada."))

    def clear_session(self, notice):
        self.session = None
        self.session_notice = notice
        self.selected_shift_id = None
        self.verified = self.logout_pending = False

    def accept_session(self, session):
        if session.info.expires_at <= datetime.now(timezone.utc):
            self.clear_session("Sesión vencida. Volvé a ingresar.")
            return
        self.session = session
        self.verified = True
        shift = session.info.active_cash_shift
        if shift is None or shift.shift_id != self.selected_shift_id:
            self.selected_shift_id = None

    def use_shift(self):
        session = self.online_session
        if session and session.info.active_cash_shift and self.job is None:
            self.selected_shift_id = session.info.active_cash_shift.shift_id
            self.render()

    def start(self, operation, accept=None, *, reject=None):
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
        self.poll_timer = self.after(75, self.poll, accept, reject)
        self.render()

    def poll(self, accept, reject):
        self.poll_timer = None
        try:
            outcome, problem = self.job.get_nowait()
        except Empty:
            self.poll_timer = self.after(75, self.poll, accept, reject)
            return
        self.job = None
        self.checked_at = datetime.now().astimezone()
        if problem is None:
            self.connection = "Disponible por conexión privada."
            if accept is not None:
                accept(outcome)
        elif reject is None or problem not in (
            ArcaProblem.FORBIDDEN, ArcaProblem.INVALID_REQUEST,
            ArcaProblem.CUSTOMER_CONFLICT, ArcaProblem.CUSTOMER_NOT_FOUND,
        ):
            self.connection = problem.value
            self.verified = False
            if problem is ArcaProblem.AUTH:
                if self.logout_pending:
                    self.clear_session("Sesión sin acceso en ARCA.")
                elif self.session is not None:
                    self.clear_session("Sesión vencida o revocada. Volvé a ingresar.")
                elif accept is not None:
                    self.session_notice = "Ingreso rechazado. Revisá el puesto y el operador."
        if problem is not None and reject is not None:
            reject(problem)
        self.render()

    def scheduled_check(self):
        self.check()
        self.check_timer = self.after(CHECK_INTERVAL_MS, self.scheduled_check)

    def stop(self, event):
        if event.widget is self:
            for timer in (self.check_timer, self.poll_timer):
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
        elif self.session is not None:
            session_status = "Sesión sin verificar"
        else:
            session_status = self.session_notice
        shift = session.info.active_cash_shift if session else None
        shift_status = ""
        if session:
            if shift is None:
                shift_status = " · Sin turno de caja disponible"
            elif self.selected_shift:
                shift_status = f" · Turno en uso {shift.business_date:%d/%m}"
            else:
                shift_status = f" · Turno disponible {shift.business_date:%d/%m}"
        self.summary.set(f"ARCA DyS · {self.connection}{checked}{checking}\n{session_status}{shift_status}")
        station = self.client.station if self.client else None
        detail = f"Puesto: {station.label}\nServidor: {station.origin}\n" if station else ""
        if session:
            detail += f"Puesto verificado: {session.info.station_id}\n"
            detail += f"Vencimiento de sesión: {session.info.expires_at.astimezone():%d/%m/%Y %H:%M}\n"
        if shift:
            detail += f"Turno: {shift.shift_id}\nApertura: {shift.opened_at.astimezone():%d/%m/%Y %H:%M}\n"
        self.detail.set(detail + self.summary.get())
        if self.fiados is not None:
            self.fiados.render()
        if self.dialog is not None and self.dialog.winfo_exists():
            ready = self.job is None
            for button, enabled in zip(self.buttons, (
                ready and station is not None, ready and self.session is None,
                ready and station is not None and self.session is None, ready and self.session is not None,
                ready and shift is not None and self.selected_shift is None,
            )):
                button.state(["!disabled" if enabled else "disabled"])


def _login_fields(operator, password):
    operator = operator.strip()
    if not 1 <= len(operator) <= 80 or not operator.isprintable() or not 1 <= len(password) <= 1024:
        raise CredentialError("Revisá el usuario y la contraseña del operador.")
    return operator, password
