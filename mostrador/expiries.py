"""Avisos opcionales de vencimiento para las líneas del pedido."""

from datetime import date
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic

from mostrador.arca import POS_PREFIX


def expiry_message(record, product_id):
    count, days, expires = record["count"], record["days"], record["expires_on"]
    if record["presentation_id"] != str(product_id) or type(count) is not int or count < 0:
        raise ValueError
    if count == 0:
        if days is not None or expires is not None:
            raise ValueError
        return ""
    if type(days) is not int or days > 7:
        raise ValueError
    day = date.fromisoformat(expires)
    if days < 0:
        return "Revisá la fecha: hay un lote vencido"
    if days == 0:
        return "Revisá la fecha: un lote vence hoy"
    return f"Revisá la fecha: un lote vence el {day:%d/%m}"


class ExpiryChecks:
    def __init__(self, arca, after, show):
        self.arca = arca
        self.after = after
        self.show = show
        self.order = None
        self.pending = {}
        self.messages = {}
        self.cache = {}
        self.session_token = None

    def keep(self, order, products):
        if self.order != order:
            self.order = order
            self.pending.clear()
            self.messages.clear()
        for mapping in (self.pending, self.messages):
            for key in mapping.keys() - products:
                del mapping[key]

    def check(self, product_id):
        session, client = self.arca.online_session, self.arca.client
        token = session.token if session else None
        if token != self.session_token:
            self.session_token = token
            self.cache.clear()
            self.pending.clear()
        if not session or not client or "read_expiries" not in session.info.permissions:
            self.publish(product_id, None)
            return
        if product_id in self.pending:
            return
        now = monotonic()
        self.cache = {key: item for key, item in self.cache.items() if item[0] > now}
        if product_id in self.cache:
            self.publish(product_id, self.cache[product_id][1])
            return

        result = self.pending[product_id] = SimpleQueue()

        def run():
            message = None
            try:
                record = client.request("GET", f"{POS_PREFIX}expiries/{product_id}", 200,
                                        operator_token=token, timeout=2)
                message = expiry_message(record, product_id)
            except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                pass
            finally:
                result.put(message)

        def poll():
            if self.pending.get(product_id) is not result:
                return
            try:
                message = result.get_nowait()
            except Empty:
                self.after(80, poll)
                return
            del self.pending[product_id]
            current = self.arca.online_session
            if not current or current.token != token or "read_expiries" not in current.info.permissions:
                return
            self.cache[product_id] = (monotonic() + (180 if message is not None else 30), message)
            self.publish(product_id, message)

        try:
            Thread(target=run, name="mostral-expiries", daemon=True).start()
        except RuntimeError:
            result.put(None)
        self.after(80, poll)

    def publish(self, product_id, message):
        self.messages[product_id] = message
        self.show(product_id, message)
