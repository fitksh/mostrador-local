"""Campos de importe que agregan los puntos de miles mientras se escribe (1000 → 1.000)."""

import tkinter as tk


def group_thousands(digits: str) -> str:
    """'1234567' → '1.234.567'."""
    head = len(digits) % 3 or 3
    groups = [digits[:head]] + [digits[index:index + 3] for index in range(head, len(digits), 3)]
    return ".".join(group for group in groups if group)


def format_amount(text: str, cursor: int | None = None) -> tuple[str, int]:
    """Agrupa los miles de un importe y devuelve el texto nuevo y dónde queda el cursor.

    Los puntos los pone el sistema: los que escribe la persona se ignoran. Los campos son de pesos
    enteros; solo se respeta una coma seguida de hasta dos dígitos por si llega un importe con
    centavos, para no cambiar su valor. El cursor queda detrás del mismo dígito que antes, así no salta al final al corregir
    un número en el medio.
    """
    cursor = len(text) if cursor is None else max(0, min(cursor, len(text)))
    whole, comma, cents = text.partition(",")
    digits = "".join(char for char in whole if char.isascii() and char.isdigit())
    cents = "".join(char for char in cents if char.isascii() and char.isdigit())
    if len(cents) > 2:
        # Una coma suelta en el medio del número no corta el importe: se ignora.
        text, cursor = text[:cursor].replace(",", "") + text[cursor:].replace(",", ""), cursor - text[:cursor].count(",")
        digits, comma, cents = digits + cents, "", ""
    kept = len(digits)
    digits = digits.lstrip("0") or ("0" if digits else "")
    dropped = kept - len(digits)
    result = group_thousands(digits) + ("," + cents if comma else "")

    before = text[:cursor]
    if "," in before:
        # El cursor está en los decimales: queda a la misma distancia de la coma.
        after_comma = len("".join(char for char in before.partition(",")[2] if char.isdigit()))
        return result, min(len(group_thousands(digits)) + 1 + after_comma, len(result))
    wanted = sum(char.isascii() and char.isdigit() for char in before) - dropped
    if wanted <= 0:
        return result, 0
    seen = 0
    for index, char in enumerate(result):
        if char.isdigit():
            seen += 1
            if seen == wanted:
                return result, index + 1
    return result, len(result)


def amount_entry(entry, variable: tk.StringVar | None = None) -> tk.StringVar:
    """Hace que un Entry o ttk.Entry muestre los puntos de miles mientras se escribe."""
    if variable is None:
        variable = tk.StringVar(entry, entry.get())
        entry.configure(textvariable=variable)
    busy = False

    def reformat(*_):
        nonlocal busy
        if busy:
            return
        text = variable.get()
        try:
            cursor = entry.index("insert")
        except tk.TclError:
            cursor = len(text)
        formatted, position = format_amount(text, cursor)
        if formatted != text:
            busy = True
            try:
                variable.set(formatted)
            finally:
                busy = False
            entry.icursor(position)

    variable.trace_add("write", reformat)
    reformat()
    return variable
