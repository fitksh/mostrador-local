"""Avisos de la caja, sin diálogos periódicos."""
from contextlib import closing
from datetime import timedelta

from mostrador.operations_backup import BA


def queues(store):
    with closing(store.connect()) as db:
        return db.execute("""
            WITH work(operator, review) AS (
                SELECT operator_id, state='review' FROM local_sale JOIN sale_outbox USING(operation_id)
                    WHERE state<>'confirmed'
                UNION ALL SELECT json_extract(command,'$.operator_id'), review IS NOT NULL
                    FROM credit_operation WHERE received_at IS NULL
                UNION ALL SELECT json_extract(creation,'$.operator_id'), creation_review IS NOT NULL
                    FROM credit_account WHERE creation IS NOT NULL
                UNION ALL SELECT operator_id, state='review' FROM supplier_outbox WHERE state IN ('pending','review')
                UNION ALL SELECT json_extract(command,'$.operator_id'), rejection IS NOT NULL
                    FROM sale_correction_pending
                UNION ALL SELECT json_extract(command,'$.operator_id'), 0 FROM cash_operation
                UNION ALL SELECT operator_id, 1 FROM sale_billing
                    WHERE state IN ('uncertain','unconfirmed','prepared','rejected')
            )
            SELECT operator, coalesce(name,operator), count(*)-sum(review), sum(review)
            FROM work LEFT JOIN operator_name ON id=operator GROUP BY operator ORDER BY name
        """).fetchall()


def queue_text(rows, current=None):
    messages = []
    for key, name, pending, review in rows:
        action = "Ingresá con " if key != current else ""
        label = "pendiente" if pending == 1 else "pendientes"
        messages.append(f"{action}{name} · {pending} {label} · {review} para revisar")
    return "   /   ".join(messages)


def session_notices(info, now, skew):
    messages = []
    strong = abs(skew) > 120
    if abs(skew) > 60:
        urgency = "¡Corregí el reloj antes de cobrar!" if strong else "Revisá el reloj."
        direction = "adelantado" if skew > 0 else "atrasado"
        messages.append(f"{urgency} Está {direction} {abs(skew):.0f} s.")
    if info.station_expires_at and info.station_expires_at - now <= timedelta(days=14):
        messages.append(f"Renová el puesto. Vence el {info.station_expires_at.astimezone(BA):%d/%m/%Y %H:%M}.")
    if info.offline_cash:
        until = info.offline_cash.valid_until
        left = until - now
        expiry = until.astimezone(BA).strftime("%H:%M")
        if left <= timedelta():
            messages.append(f"Efectivo sin conexión vencido a las {expiry}. Volvé a ingresar.")
        else:
            warning = "Por vencer. " if left <= timedelta(minutes=30) else ""
            messages.append(f"{warning}Efectivo sin conexión hasta las {expiry}.")
    return messages, strong
