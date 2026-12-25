"""Consultas del QR del mostrador. Sólo el hilo de Tk toca el pedido y la ventana."""

from queue import Empty, SimpleQueue
from threading import Thread

from mostrador.arca import ArcaError, ArcaProblem


POLL_MS = 2500


class QrRequests:
    def __init__(self, window, receive):
        self.window = window
        self.receive = receive
        self.timer = None
        self.running = False

    def stop(self):
        if self.timer is not None:
            self.window.after_cancel(self.timer)
            self.timer = None

    def later(self, callback):
        self.stop()
        self.timer = self.window.after(POLL_MS, callback)

    def start(self, client, session, action, attempt=None):
        if self.running:
            return
        self.stop()
        self.running = True
        replies = SimpleQueue()

        def run():
            try:
                if action == "status":
                    result = client.qr_status(session)
                elif action == "create":
                    result = client.create_qr(session, attempt.id, attempt.shift_id, attempt.amount)
                elif action == "cancel":
                    result = client.cancel_qr(session, attempt.id)
                else:
                    result = client.get_qr(session, attempt.id)
            except ArcaError as error:
                replies.put(error)
            except Exception:
                replies.put(ArcaError(ArcaProblem.RESPONSE))
            else:
                replies.put(result)

        Thread(target=run, name="mostral-qr", daemon=True).start()
        self.timer = self.window.after(75, self._poll, replies, action, attempt)

    def _poll(self, replies, action, attempt):
        try:
            result = replies.get_nowait()
        except Empty:
            self.timer = self.window.after(75, self._poll, replies, action, attempt)
            return
        self.timer = None
        self.running = False
        self.receive(action, attempt, result)
