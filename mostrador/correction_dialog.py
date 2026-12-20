"""Formulario de corrección sobre las líneas y cobros originales."""

import tkinter as tk
from tkinter import messagebox, ttk

from mostrador.window_placement import CenteredDialog
from mostrador.amount_input import amount_entry
from mostrador.cart import CartError, money
from mostrador.sale_history import METHODS, quantity_label


class CorrectionDialog(CenteredDialog):
    def __init__(self, parent, options, shift, kind):
        self.options, self.shift, self.kind = options, shift, kind
        self.quantities = {}
        self.allocations = []
        self.refunds = {}
        self.reason = tk.StringVar(parent)
        self.total = tk.StringVar(parent)
        self.result = None
        title = "Anular venta" if kind == "void" else "Registrar devolución"
        super().__init__(parent, title)

    def body(self, parent):
        ttk.Label(parent, text=f"Turno del ajuste {self.shift}").pack(anchor="w")
        ttk.Label(parent, text="Motivo").pack(anchor="w", pady=(6, 0))
        reason = ttk.Entry(parent, textvariable=self.reason, width=65)
        reason.pack(fill="x", pady=(2, 8))
        scrolling = ttk.Frame(parent)
        scrolling.pack(fill="both", expand=True)
        canvas = tk.Canvas(scrolling, width=580, height=320, highlightthickness=0)
        scroll = ttk.Scrollbar(scrolling, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        rows = ttk.Frame(canvas, padding=(0, 0, 12, 8))
        content = canvas.create_window(0, 0, anchor="nw", window=rows)
        rows.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content, width=e.width))
        self.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-e.delta // 120, "units"))

        ttk.Label(rows, text="Líneas a corregir").pack(anchor="w")
        for number, maximum in self.options.lines.items():
            line = self.options.sale["lines"][number - 1]
            row = ttk.Frame(rows)
            row.pack(fill="x", pady=(3, 0))
            label = f"{number} · {line['description']} · Saldo {quantity_label(line, maximum)}"
            ttk.Label(row, text=label, wraplength=445).pack(side="left", anchor="w")
            value = self.quantities[number] = tk.StringVar(self, str(maximum) if self.kind == "void" else "")
            tk_entry = ttk.Entry(row, textvariable=value, width=10)
            tk_entry.pack(side="right")
            if self.kind == "void":
                tk_entry.state(["readonly"])
            value.trace_add("write", self.preview)

        ttk.Label(rows, text="Reparto del ajuste").pack(anchor="w", pady=(14, 3))
        for number, maximum in self.options.payments.items():
            method = self.options.sale["payments"][number - 1]["method"]
            name = METHODS.get(method, method)
            area = ttk.Frame(rows)
            area.pack(fill="x", pady=(3, 0))
            if method in ("cash", "mercado_pago", "on_account"):
                action = {"cash": "Efectivo a reintegrar", "mercado_pago": "Reintegro acreditado en Mercado Pago",
                          "on_account": "Descontar de la deuda"}[method]
                self.allocation_row(area, number, f"{number} · {action} · Saldo {money(maximum)}")
                if method == "on_account":
                    reimbursed = ttk.Frame(area)
                    reimbursed.pack(fill="x")
                    self.refunds[number] = reimbursed
                    ttk.Button(area, text="Agregar abono previo en efectivo",
                               command=lambda key=number: self.add_credit(key)).pack(anchor="w", pady=(2, 0))
            else:
                ttk.Label(area, text=f"{number} · {name} · Requiere conciliación", wraplength=510).pack(anchor="w")
        ttk.Label(parent, textvariable=self.total, justify="left").pack(anchor="w", pady=(8, 0))
        self.preview()
        return reason

    def allocation_row(self, parent, number, caption, *, credit=False):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(3, 0))
        ttk.Label(row, text=caption, wraplength=440).pack(side="left")
        value = tk.StringVar(self)
        entry = ttk.Entry(row, textvariable=value, width=12)
        entry.pack(side="right")
        amount_entry(entry, value)
        identifier = tk.StringVar(self)
        if credit:
            form = ttk.Frame(parent)
            form.pack(fill="x")
            ttk.Label(form, text="ID del abono en efectivo").pack(side="left")
            ttk.Entry(form, textvariable=identifier, width=39).pack(side="left", padx=(4, 0))
        self.allocations.append((number, value, identifier, credit))

    def add_credit(self, number):
        if len(self.allocations) < 40:
            self.allocation_row(self.refunds[number], number, "Efectivo a devolver del abono", credit=True)

    def preview(self, *_):
        total = 0
        for number, value in self.quantities.items():
            text = value.get().strip()
            if text.isascii() and text.isdecimal() and len(text) <= 9:
                count = int(text)
                if count <= self.options.lines[number]:
                    total += self.options.amount(number, count)
        self.total.set(f"Importe del ajuste {money(total)}")

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=4)
        buttons.pack()
        ttk.Button(buttons, text="Registrar…", command=self.ok).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancelar", command=self.cancel).pack(side="left", padx=4)
        self.bind("<Escape>", self.cancel)

    def validate(self):
        try:
            if any(credit and value.get().strip() and not reference.get().strip()
                   for _, value, reference, credit in self.allocations):
                raise CartError("Ingresá el ID del abono previo que corresponde al reintegro.")
            fields, total = self.options.correction(
                self.kind, self.reason.get(), {key: item.get() for key, item in self.quantities.items()},
                [(number, value.get(), reference.get()) for number, value, reference, _ in self.allocations],
            )
        except CartError as error:
            messagebox.showerror(self.title(), str(error), parent=self)
            return False
        if not messagebox.askyesno(self.title(), f"¿Registrar el ajuste de {money(total)} en este turno?",
                                   default=messagebox.NO, parent=self):
            return False
        self.result = fields
        return True
