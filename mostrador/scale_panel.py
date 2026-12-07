"""Lectura de balanza en el carrito sin esperar al puerto en Tk."""

import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from time import monotonic
from tkinter import ttk

from mostrador.cart import money
from mostrador.catalog import SALE_UNITS
from mostrador.scale import (
    POLL_INTERVAL, AuraReader, ScaleCapture, ScaleConfig, ScaleError, SimulatedAura, open_serial,
)


def weight_text(grams: int) -> str:
    return f"{grams / 1000:.3f}".replace(".", ",") + " kg"


class ScalePanel(ttk.LabelFrame):
    def __init__(self, parent, settings_path):
        super().__init__(parent, text="Balanza", padding=(8, 4))
        self.product = None
        self.capture = ScaleCapture()
        self.reader = None
        self.executor = None
        self.future = None
        self.timer = None
        self.next_poll = 0.0
        self.unavailable = "Configurá el puerto del puesto en balanza.json."
        self.detail = tk.StringVar(self)
        self.reading = tk.StringVar(self)
        ttk.Label(self, textvariable=self.detail, wraplength=640).grid(row=0, column=0, sticky="w")
        ttk.Label(self, textvariable=self.reading, wraplength=490).grid(row=1, column=0, sticky="w")
        self.columnconfigure(0, weight=1)

        try:
            config = ScaleConfig.load(settings_path)
        except ScaleError as exc:
            self.unavailable = str(exc)
        else:
            if config.simulation:
                self.configure(text="Balanza · simulador")
                simulator = SimulatedAura()
                self.reader = AuraReader(lambda: simulator)
                scenarios = ttk.Combobox(self, state="readonly", values=tuple(simulator.SCENARIOS), width=16)
                scenarios.current(0)
                scenarios.grid(row=1, column=1, padx=(6, 0), sticky="e")
                scenarios.bind("<<ComboboxSelected>>", lambda _: self.change_scenario(simulator, scenarios.get()))
            elif config.port:
                self.configure(text=f"Balanza · {config.port}")
                self.reader = AuraReader(lambda: open_serial(config.port))
        if self.reader is not None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aura")
            self.bind("<Destroy>", self.shutdown)
        self.render()

    def start(self):
        if self.executor is not None and self.timer is None:
            self.tick()

    def stop(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
            self.future = None
            self.capture.clear()
            self.executor.submit(self.reader.close)

    def shutdown(self, event):
        if event.widget is self:
            self.stop()
            self.executor.shutdown(wait=False)

    def change_scenario(self, simulator, scenario):
        simulator.select(scenario)
        self.future = None
        self.capture.clear()
        self.render()

    def collect(self):
        if self.future is not None and self.future.done():
            self.capture.observe(self.future.result())
            self.future = None

    def tick(self):
        self.collect()
        now = monotonic()
        if self.future is None and now >= self.next_poll:
            self.future = self.executor.submit(self.reader.sample)
            self.next_poll = now + POLL_INTERVAL
        self.render()
        self.timer = self.after(60, self.tick)

    def select_product(self, line):
        self.product = line
        self.render()

    def current_grams(self) -> int:
        self.collect()
        now = monotonic()
        grams = self.capture.available(now)
        if grams is None:
            raise ScaleError(self.capture.status(now) if self.reader else self.unavailable)
        return grams

    def mark_captured(self):
        self.capture.locked = True
        self.render()

    def render(self):
        now = monotonic()
        sample = self.capture.current(now)
        grams = sample.grams if sample is not None else None
        weight = f"{weight_text(grams)} netos · " if grams is not None else ""
        status = self.capture.status(now) if self.reader else self.unavailable
        self.reading.set(f"{weight}{status}")
        if self.product is None:
            self.detail.set("")
            return
        line = self.product
        reference = f"{money(line.reference_price)} / {SALE_UNITS[line.price_base]}"
        amount = "—" if grams is None or grams < 0 else money(replace(line, net_grams=grams).amount)
        self.detail.set(f"{line.product.name[:60]} · {reference} · Importe {amount}")
