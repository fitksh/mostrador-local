"""Small validated form used by the ARCA controls."""

from tkinter import messagebox, ttk

from mostrador.window_placement import CenteredDialog
from mostrador.amount_input import amount_entry
from mostrador.credentials import CredentialError


class EntryDialog(CenteredDialog):
    def __init__(self, parent, title, fields, parse, note=None):
        self.note = note
        self.fields = fields
        self.parse = parse
        super().__init__(parent, title)

    def body(self, parent):
        self.entries = []
        offset = 0
        if self.note:
            ttk.Label(parent, text=self.note, justify="left", wraplength=520).grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
            offset = 1
        for index, (label, value, masked, *options) in enumerate(self.fields, offset):
            ttk.Label(parent, text=label).grid(row=index, column=0, sticky="w", padx=(0, 8))
            entry = ttk.Entry(parent, width=45, show="*" if masked else "")
            entry.insert(0, value)
            entry.grid(row=index, column=1, sticky="ew", pady=3)
            if "amount" in options:
                amount_entry(entry)
            self.entries.append(entry)
        return self.entries[0]

    def validate(self):
        try:
            self.result = self.parse(*(entry.get() for entry in self.entries))
        except CredentialError as error:
            messagebox.showerror(self.title(), str(error), parent=self)
            return False
        for entry in self.entries:
            entry.delete(0, "end")
        return True
