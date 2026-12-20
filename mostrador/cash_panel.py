"""Mostral cash drawer window and coordinated shift close."""

import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal
from tkinter import ttk

from mostrador.connection_ui import CONNECTED
from mostrador.window_placement import center_window
from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError, money
from mostrador.cash import CashClient, ready_stations, shift_summary
from mostrador.checkout import read_amount
from mostrador.credentials import CredentialError
from mostrador.entry_dialog import EntryDialog
from mostrador.sale_sync import NETWORK_DOWN, sync_next

CASH_READ = {"sell", "open_cash", "move_cash", "close_cash", "collect_credit"}
TITLES = {"open_shift": "Apertura", "cash_movement": "Movimiento", "cash_checkpoint": "Preparación",
          "close_shift": "Cierre", "cancel": "Cancelación"}


def _amount(value):
    try:
        return f"{read_amount(value):.2f}"
    except CartError as error:
        raise CredentialError(str(error)) from None


def _movement(value, reason):
    amount = _amount(value)
    reason = reason.strip()
    if Decimal(amount) <= 0 or not 1 <= len(reason) <= 200 or not reason.isprintable():
        raise CredentialError("Ingresá un importe positivo y un motivo de hasta 200 caracteres.")
    return amount, reason


class CashWindow(tk.Toplevel):
    def __init__(self, panel):
        super().__init__(panel)
        self.withdraw()
        self.panel = panel
        self.title("Caja de Mostral")
        self.transient(panel.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.bind("<Escape>", lambda _: self.withdraw())
        self.report = None
        self.report_token = None
        self.fresh = False
        self.message = tk.StringVar(self)
        self.header = tk.StringVar(self)
        self.totals = tk.StringVar(self)
        self.summary = tk.StringVar(self)

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.header, justify="left", wraplength=580).pack(anchor="w")
        ttk.Label(frame, textvariable=self.totals, justify="left", wraplength=580).pack(anchor="w", pady=(8, 4))
        ttk.Label(frame, textvariable=self.summary, justify="left", wraplength=580).pack(anchor="w", pady=(0, 4))
        rows = ttk.Frame(frame)
        rows.pack(fill="x", pady=(4, 0))
        self.stations = ttk.Treeview(rows, columns=("seq", "state"), show="tree headings", height=5)
        self.stations.heading("#0", text="Puesto")
        self.stations.heading("seq", text="Última secuencia")
        self.stations.heading("state", text="Confirmación")
        self.stations.column("#0", width=150)
        self.stations.column("seq", width=120, anchor="center")
        self.stations.column("state", width=280)
        scroll = ttk.Scrollbar(rows, orient="vertical", command=self.stations.yview)
        self.stations.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.stations.pack(side="left", fill="x", expand=True)
        ttk.Label(frame, textvariable=self.message, justify="left", wraplength=580).pack(anchor="w", pady=(8, 0))
        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(8, 0))
        self.buttons = {}
        for index, (key, label, command) in enumerate((
            ("refresh", "Consultar caja", self.refresh), ("open", "Abrir turno…", self.open_shift),
            ("deposit", "Registrar ingreso…", lambda: self.move("deposit")),
            ("withdrawal", "Registrar retiro…", lambda: self.move("withdrawal")),
            ("prepare", "Preparar o actualizar cierre", self.prepare),
            ("cancel", "Cancelar preparación", self.cancel_prepare),
            ("close", "Confirmar arqueo…", self.close_shift), ("recover", "Recuperar operación", self.recover),
        )):
            button = self.buttons[key] = ttk.Button(actions, text=label, command=command)
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=3)
        self.render()

    @property
    def session(self):
        session = self.panel.session
        if (session and not self.panel.logout_pending and session.info.expires_at > datetime.now(timezone.utc)
                and session.info.permissions & CASH_READ):
            return session
        return None

    def show(self):
        center_window(self)
        self.deiconify()
        self.lift()
        self.refresh()

    def context(self):
        session, store = self.session, self.panel.cash_store
        if session is None or store is None:
            return None, None, None
        info = session.info
        pending = store.pending(info.station_id)
        current = info.active_cash_shift
        shift_id = (pending.command.get("shift_id") if pending else None) or (
            str(current.shift_id) if current else store.last_paused_shift(info.station_id))
        return shift_id, pending, store.progress(info.station_id, shift_id) if shift_id else None

    def render(self):
        session = self.session
        try:
            shift_id, pending, progress = self.context()
        except sqlite3.Error:
            shift_id = pending = progress = None
            self.panel_state("No se pudo leer la base operativa de caja.")
            return
        if not session or self.panel.cash_store is None:
            self.panel_state("Ingresá un operador con acceso a caja y una base operativa disponible.")
            return
        info = session.info
        current = info.active_cash_shift
        active = current is not None and str(current.shift_id) == shift_id
        paused = progress is not None and progress.paused
        station = self.panel.client.station.label
        heading = f"Operador {session.operator} · Puesto {station}\nCajón {info.cash_register_id or 'sin asignar'}"
        if shift_id:
            heading += f"\nTurno {shift_id}"
        if progress:
            heading += f"\nÚltima secuencia local {progress.last_sale_seq} · Pendientes {progress.pending}"
            if paused and active:
                heading += " · Cobros pausados"
        if pending:
            heading += f"\n{TITLES[pending.kind]} pendiente de confirmar · {pending.id}"
        self.header.set(heading)

        report = self.report if (self.report and self.report_token == session.token
                                 and ("close_cash" in info.permissions or "stations" not in self.report)
                                 and self.report["shift"]["shift_id"] == shift_id) else None
        central = report["shift"] if report else None
        fresh = bool(central and self.fresh and self.panel.online_session)
        closed = central is not None and central["status"] == "closed"
        close_id = progress.close_id if progress else None
        if close_id or (closed and fresh):
            detail = f"Cierre confirmado · {close_id}" if close_id else "Cierre confirmado por ARCA"
            if closed:
                detail += (f"\nEsperado {money(Decimal(central['expected_cash']))} · "
                           f"Contado {money(Decimal(central['counted_cash']))} · Diferencia {money(Decimal(central['difference']))}")
            else:
                detail += "\nConsultá ARCA para ver la diferencia."
        elif central:
            detail = ("Resumen provisional" if fresh else "Resumen provisional · Última lectura de ARCA")
            detail += f"\nFondo {money(Decimal(central['opening_cash']))} · Esperado {money(Decimal(central['expected_cash']))}"
        else:
            detail = "Resumen provisional · Falta consultar ARCA." if shift_id else "Sin turno abierto para este cajón."
        self.totals.set(detail)
        lines = shift_summary(report, cash=False)
        self.summary.set("Resumen del turno\n" + "\n".join(lines) if lines else "")
        self.render_stations(report)

        ready = self.panel.job is None and not self.panel.editing
        online = ready and self.panel.online_session is not None and pending is None
        can_move = online and active and not paused and "move_cash" in info.permissions
        enabled = {
            "refresh": ready, "open": online and current is None and info.cash_register_id and "open_cash" in info.permissions,
            "deposit": can_move, "withdrawal": can_move,
            "prepare": ready and pending is None and active,
            "cancel": ready and pending is None and active and paused,
            "close": online and active and paused and not progress.pending and fresh and ready_stations(report)
                     and "close_cash" in info.permissions,
            "recover": ready and pending is not None,
        }
        for key, button in self.buttons.items():
            button.state(["!disabled" if enabled[key] else "disabled"])

    def panel_state(self, text):
        self.header.set(text)
        self.totals.set("")
        self.summary.set("")
        self.render_stations(None)
        for button in self.buttons.values():
            button.state(["disabled"])

    def render_stations(self, report):
        self.stations.delete(*self.stations.get_children())
        for row in report.get("stations", []) if report else []:
            pending = row["pending_operations"]
            if row["sequence_has_gaps"]:
                state = "Secuencia incompleta"
            elif pending is None:
                state = "Falta confirmación del puesto"
            elif pending:
                state = "Operaciones pendientes o preparación cancelada"
            elif row["confirmed_sale_seq"] is None:
                state = "Secuencia local y central distintas"
            else:
                state = "Listo para cerrar"
            self.stations.insert("", "end", text=row["name"], values=(row["last_sale_seq"], state))

    def _run(self, task, message):
        panel = self.panel
        session, transport, store, outbox = self.session, panel.client, panel.cash_store, panel.outbox
        if session is None or panel.job is not None or store is None:
            self.message.set("Esperá la consulta actual o ingresá un operador de caja.")
            return
        self.fresh = False
        self.message.set(message)

        def run():
            try:
                updated, target, text = task(transport, session, store, outbox)
                return updated, target, text, None
            except (CartError, sqlite3.Error) as error:
                text = str(error) if isinstance(error, CartError) else "No se pudo escribir o leer la base de caja."
                return None, None, text, None
            except ArcaError as error:
                return None, None, error.problem.value, error.problem

        def finished(outcome):
            updated, report, text, problem = outcome
            if updated is not None:
                panel.accept_session(updated)
                panel.connection = CONNECTED
            if problem in NETWORK_DOWN or problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE, ArcaProblem.SERVICE):
                panel.connection_lost(problem)
            if report:
                self.report, self.report_token = report, updated.token if updated is not None else session.token
                self.fresh = True
            self.message.set(text)

        panel.start(run, finished, update_connection=False)

    @staticmethod
    def _read(api, store, shift_id=None):
        info = api.session.info
        if shift_id is None:
            current = info.active_cash_shift
            shift_id = current.shift_id if current else store.last_paused_shift(info.station_id)
        return api.read(shift_id) if shift_id else None

    def refresh(self):
        if not self.session or self.panel.job is not None:
            self.render()
            return

        def task(transport, session, store, _outbox):
            updated = transport.refresh(session)
            return updated, self._read(CashClient(transport, updated), store), ""

        self._run(task, "Consultando ARCA…")

    def _form(self, title, fields, parse, note=None):
        self.panel.editing = True
        try:
            return EntryDialog(self, title, fields, parse, note).result
        finally:
            self.panel.editing = False

    def open_shift(self):
        session = self.session
        if session is None:
            return
        amount = self._form("Abrir turno de caja", (("Fondo inicial $", "", False, "amount"),), _amount)
        if amount is not None:
            self._submit("open_shift", cash_register_id=str(session.info.cash_register_id), opening_cash=amount)

    def move(self, kind):
        title = "Registrar ingreso" if kind == "deposit" else "Registrar retiro"
        shift_id, _, _ = self.context()
        result = self._form(title, (("Importe $", "", False, "amount"), ("Motivo", "", False)), _movement)
        if result is not None:
            amount, reason = result
            self._submit("cash_movement", shift_id=shift_id, kind=kind, amount=amount, reason=reason)

    def prepare(self):
        shift_id, _, _ = self.context()
        if shift_id is not None:
            self._submit("cash_checkpoint", shift_id=shift_id)

    def cancel_prepare(self):
        shift_id, _, _ = self.context()
        if shift_id is not None:
            self._submit("cancel", shift_id=shift_id)

    def close_shift(self):
        report = self.report
        if not report or not ready_stations(report):
            return
        shift = report["shift"]
        title = f"Confirmar arqueo · Esperado {money(Decimal(shift['expected_cash']))}"
        note = "Resumen del turno\n" + "\n".join(shift_summary(report))
        amount = self._form(title, (("Efectivo contado $", "", False, "amount"),), _amount, note)
        if amount is not None:
            self._submit("close_shift", shift_id=shift["shift_id"], counted_cash=amount, reviewed=report)

    def recover(self):
        _, pending, _ = self.context()
        if pending:
            self._submit(pending.kind, pending=pending)

    def _submit(self, action, *, shift_id=None, pending=None, reviewed=None, **fields):
        def task(transport, session, store, outbox):
            if action == "cash_checkpoint" and pending is None:
                store.freeze(session.info.station_id, shift_id)
            updated = transport.refresh(session)
            info = updated.info
            api = CashClient(transport, updated)
            current = info.active_cash_shift
            if pending is None:
                if (action == "open_shift" and (current or str(info.cash_register_id) != fields["cash_register_id"])) or (
                    shift_id is not None and (current is None or str(current.shift_id) != shift_id)
                ):
                    return updated, self._read(api, store, shift_id), "Cambió el turno en ARCA. Revisá su estado."
                if action == "cash_checkpoint" and "sell" in info.permissions:
                    while outbox.has_due(info, shift_id=shift_id):
                        problem = sync_next(outbox, transport, updated, shift_id=shift_id)
                        if problem in NETWORK_DOWN or problem is ArcaProblem.AUTH:
                            raise ArcaError(problem)
                if reviewed is not None:
                    current_report = api.read(shift_id)
                    stations = ready_stations(current_report)
                    if (not stations or stations != ready_stations(reviewed)
                            or current_report["shift"]["expected_cash"] != reviewed["shift"]["expected_cash"]):
                        return updated, current_report, "Cambió la preparación o el efectivo esperado. Revisá el arqueo."
                    fields["stations"] = stations
            try:
                operation = pending or store.stage(transport.station.origin, info, action, shift_id=shift_id, **fields)
                resource = api.deliver(store, operation, recover=pending is not None)
            except CartError as error:
                return updated, self._read(api, store, shift_id or (pending and pending.command.get("shift_id"))), str(error)
            target = resource if action == "open_shift" else operation.command["shift_id"]
            updated = transport.refresh(updated)
            message = f"{TITLES[action]} · Confirmación de ARCA {operation.id}"
            if action == "cash_checkpoint" and operation.command["pending_operations"]:
                message = ("El puesto sigue pausado y tiene operaciones pendientes. "
                           "Revisá la cola de ventas y actualizá la preparación cuando queden confirmadas.")
            if action == "cancel":
                message = "Preparación cancelada en este puesto. Ya podés volver a cobrar en el turno vigente."
            return updated, self._read(CashClient(transport, updated), store, target), message

        self._run(task, f"{TITLES[action]} · Consultando ARCA…")
