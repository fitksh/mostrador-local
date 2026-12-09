"""Envío RAW de tickets ESC/POS a una cola de Windows (MOST-32).

Antes de enviar consulta el estado de la cola. Si el trabajo queda trabado (sin papel, tapa abierta,
fuera de línea), lo borra antes de avisar, así un reintento no deja dos tickets esperando en la cola.
"""

import ctypes as ct
import os
from ctypes import wintypes as win
from time import monotonic, sleep

from mostrador.thermal_ticket import PaperOut, TicketError

PAPER_OUT = 0x10                       # PRINTER_STATUS_PAPER_OUT
PRINTER_ATTENTION = 0x2 | 0x8 | 0x80 | 0x400 | 0x1000 | 0x400000  # error, atasco, fuera de línea, ...
WORK_OFFLINE = 0x400                   # PRINTER_ATTRIBUTE_WORK_OFFLINE
JOB_PAPER_OUT = 0x40
JOB_ATTENTION = 0x1 | 0x2 | 0x20 | 0x40 | 0x200 | 0x400
JOB_DONE = 0x80 | 0x1000               # PRINTED / COMPLETE
JOB_NOT_FOUND = (87, 1168)
JOB_CONTROL_DELETE = 5
WAIT_SECONDS = 8


class _DocInfo(ct.Structure):
    _fields_ = [("name", win.LPWSTR), ("output", win.LPWSTR), ("datatype", win.LPWSTR)]


class _PrinterInfo2(ct.Structure):
    _fields_ = [
        ("server", win.LPWSTR), ("name", win.LPWSTR), ("share", win.LPWSTR), ("port", win.LPWSTR),
        ("driver", win.LPWSTR), ("comment", win.LPWSTR), ("location", win.LPWSTR), ("devmode", ct.c_void_p),
        ("separator", win.LPWSTR), ("processor", win.LPWSTR), ("datatype", win.LPWSTR),
        ("parameters", win.LPWSTR), ("security", ct.c_void_p), ("attributes", win.DWORD),
        ("priority", win.DWORD), ("default_priority", win.DWORD), ("start_time", win.DWORD),
        ("until_time", win.DWORD), ("status", win.DWORD), ("jobs", win.DWORD), ("ppm", win.DWORD),
    ]


class _JobInfo1(ct.Structure):
    _fields_ = [("id", win.DWORD), ("printer", win.LPWSTR), ("machine", win.LPWSTR), ("user", win.LPWSTR),
                ("document", win.LPWSTR), ("datatype", win.LPWSTR), ("status_text", win.LPWSTR),
                ("status", win.DWORD)]


class WinSpool:
    """Llamadas mínimas a winspool.drv. Separadas para poder simular la cola en las pruebas."""

    def __init__(self):
        if os.name != "nt":
            raise TicketError("La impresión de tickets por cola de Windows está disponible en Windows.")
        spool = ct.WinDLL("winspool.drv", use_last_error=True)

        def api(name, result, *arguments):
            function = getattr(spool, name)
            function.restype, function.argtypes = result, arguments
            return function

        pointer, dword_pointer = ct.c_void_p, ct.POINTER(win.DWORD)
        self._open = api("OpenPrinterW", win.BOOL, win.LPWSTR, ct.POINTER(win.HANDLE), pointer)
        self._close = api("ClosePrinter", win.BOOL, win.HANDLE)
        self._get_printer = api("GetPrinterW", win.BOOL, win.HANDLE, win.DWORD, pointer, win.DWORD, dword_pointer)
        self._start = api("StartDocPrinterW", win.DWORD, win.HANDLE, win.DWORD, ct.POINTER(_DocInfo))
        self._start_page = api("StartPagePrinter", win.BOOL, win.HANDLE)
        self._write = api("WritePrinter", win.BOOL, win.HANDLE, pointer, win.DWORD, dword_pointer)
        self._end_page = api("EndPagePrinter", win.BOOL, win.HANDLE)
        self._end = api("EndDocPrinter", win.BOOL, win.HANDLE)
        self._get_job = api("GetJobW", win.BOOL, win.HANDLE, win.DWORD, win.DWORD, pointer, win.DWORD, dword_pointer)
        self._set_job = api("SetJobW", win.BOOL, win.HANDLE, win.DWORD, win.DWORD, pointer, win.DWORD)

    @staticmethod
    def _error(action):
        code = ct.get_last_error()
        return TicketError(f"{action}{f' (Windows {code})' if code else ''}.")

    def open(self, name):
        handle = win.HANDLE()
        if not self._open(name, ct.byref(handle), None):
            raise self._error(f"No se encontró la cola de tickets «{name}»")
        return handle

    def close(self, handle):
        self._close(handle)

    def printer_state(self, handle):
        needed = win.DWORD()
        self._get_printer(handle, 2, None, 0, ct.byref(needed))
        buffer = ct.create_string_buffer(max(needed.value, ct.sizeof(_PrinterInfo2)))
        if not self._get_printer(handle, 2, buffer, len(buffer), ct.byref(needed)):
            raise self._error("No se pudo consultar la impresora de tickets")
        info = _PrinterInfo2.from_buffer(buffer)
        return info.status, info.attributes

    def write_raw(self, handle, document, data):
        info = _DocInfo(document, None, "RAW")
        job = self._start(handle, 1, ct.byref(info))
        if not job:
            raise self._error("Windows no aceptó el ticket")
        try:
            written = win.DWORD()
            if not (self._start_page(handle) and self._write(handle, data, len(data), ct.byref(written))
                    and written.value == len(data) and self._end_page(handle)):
                self.cancel(handle, job)
                raise self._error("No se pudo enviar el ticket completo")
        finally:
            self._end(handle)
        return job

    def job_status(self, handle, job):
        needed = win.DWORD()
        self._get_job(handle, job, 1, None, 0, ct.byref(needed))
        if needed.value:
            buffer = ct.create_string_buffer(needed.value)
            if self._get_job(handle, job, 1, buffer, len(buffer), ct.byref(needed)):
                return _JobInfo1.from_buffer(buffer).status
        if ct.get_last_error() in JOB_NOT_FOUND:
            return None
        raise self._error("No se pudo consultar el ticket en la cola")

    def cancel(self, handle, job):
        self._set_job(handle, job, 0, None, JOB_CONTROL_DELETE)


class WindowsRawPrinter:
    def __init__(self, name, *, spool=None, clock=monotonic, pause=sleep):
        self.name = name
        self.spool = spool
        self.clock, self.pause = clock, pause

    def send(self, document, data):
        spool = self.spool or WinSpool()
        handle = spool.open(self.name)
        try:
            status, attributes = spool.printer_state(handle)
            if status & PAPER_OUT:
                raise PaperOut("La impresora de tickets no tiene papel. Cambiá el rollo y reintentá.")
            if status & PRINTER_ATTENTION or attributes & WORK_OFFLINE:
                raise TicketError("La impresora de tickets requiere atención: revisá cable, tapa y encendido.")
            job = spool.write_raw(handle, document, data)
            deadline = self.clock() + WAIT_SECONDS
            while True:
                state = spool.job_status(handle, job)
                if state is None or state & JOB_DONE:
                    return job
                if state & JOB_ATTENTION or self.clock() >= deadline:
                    spool.cancel(handle, job)
                    if state & JOB_PAPER_OUT:
                        raise PaperOut("La impresora se quedó sin papel. Se canceló el ticket: cambiá el rollo y reintentá.")
                    raise TicketError("El ticket no salió y se canceló en la cola. Revisá la impresora y reintentá.")
                self.pause(0.2)
        finally:
            spool.close(handle)
