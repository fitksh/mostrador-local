"""Imprime lotes de Mostral por USB o por Bluetooth en Windows."""

import ctypes as ct
import os
import re
from contextlib import contextmanager
from ctypes import wintypes as win
from dataclasses import dataclass
from threading import Lock
from time import monotonic, sleep

from mostrador.bluetooth_print import BluetoothPrintError, send_bluetooth
from mostrador.label_art import DPI, iter_label_images


class LabelPrintError(RuntimeError):
    pass


@dataclass(frozen=True)
class PrintReceipt:
    printer: str
    job_ids: tuple[int, ...]
    confirmed_copies: int = 0

    @property
    def copies(self):
        return len(self.job_ids) if self.job_ids else self.confirmed_copies


class _PrinterInfo(ct.Structure):
    _fields_ = [
        ("server", win.LPWSTR), ("name", win.LPWSTR), ("share", win.LPWSTR),
        ("port", win.LPWSTR), ("driver", win.LPWSTR), ("comment", win.LPWSTR),
        ("location", win.LPWSTR), ("devmode", ct.c_void_p), ("separator", win.LPWSTR),
        ("processor", win.LPWSTR), ("datatype", win.LPWSTR), ("parameters", win.LPWSTR),
        ("security", ct.c_void_p), ("attributes", win.DWORD), ("priority", win.DWORD),
        ("default_priority", win.DWORD), ("start_time", win.DWORD), ("until_time", win.DWORD),
        ("status", win.DWORD), ("jobs", win.DWORD), ("ppm", win.DWORD),
    ]


class _JobInfo(ct.Structure):
    # Prefijo de JOB_INFO_1W hasta Status.
    _fields_ = [
        ("id", win.DWORD), ("printer", win.LPWSTR), ("machine", win.LPWSTR),
        ("user", win.LPWSTR), ("document", win.LPWSTR), ("datatype", win.LPWSTR),
        ("status_text", win.LPWSTR), ("status", win.DWORD),
    ]


class _PrintMode(ct.Structure):
    # Parte pública de DEVMODEW hasta dmFormName. Se conserva el búfer privado del controlador.
    _fields_ = [
        ("device", win.WCHAR * 32), ("spec_version", win.WORD), ("driver_version", win.WORD),
        ("size", win.WORD), ("extra", win.WORD), ("fields", win.DWORD),
        ("orientation", ct.c_short), ("paper", ct.c_short), ("length", ct.c_short),
        ("width", ct.c_short), ("scale", ct.c_short), ("copies", ct.c_short),
        ("source", ct.c_short), ("quality", ct.c_short), ("color", ct.c_short),
        ("duplex", ct.c_short), ("y_resolution", ct.c_short), ("tt_option", ct.c_short),
        ("collate", ct.c_short), ("form", win.WCHAR * 32),
    ]


class _DocInfo(ct.Structure):
    _fields_ = [
        ("size", ct.c_int), ("name", win.LPCWSTR), ("output", win.LPCWSTR),
        ("datatype", win.LPCWSTR), ("flags", win.DWORD),
    ]


class _BitmapInfo(ct.Structure):
    _fields_ = [
        ("size", win.DWORD), ("width", win.LONG), ("height", win.LONG),
        ("planes", win.WORD), ("bits", win.WORD), ("compression", win.DWORD),
        ("image_size", win.DWORD), ("x_pixels_per_meter", win.LONG),
        ("y_pixels_per_meter", win.LONG), ("colors", win.DWORD), ("important", win.DWORD),
    ]


_PRINTER_ENUM_LOCAL = 2
_PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x400
_ATTENTION_STATUS = 0x2 | 0x8 | 0x10 | 0x40 | 0x80 | 0x1000 | 0x100000 | 0x400000
_JOB_NEEDS_ATTENTION = 0x1 | 0x2 | 0x4 | 0x20 | 0x40 | 0x100 | 0x200 | 0x400
_JOB_SENT = 0x80 | 0x1000  # JOB_STATUS_PRINTED / JOB_STATUS_COMPLETE.
_JOB_NOT_FOUND = (87, 1168)  # Windows puede liberar el trabajo al terminar el envío.
_SPOOL_TIMEOUT_SECONDS = 30
_DM_IN_BUFFER = 8
_DM_OUT_BUFFER = 2
_DM_ORIENTATION = 0x1
_DM_PAPERSIZE = 0x2
_DM_PAPERLENGTH = 0x4
_DM_PAPERWIDTH = 0x8
_DM_SCALE = 0x10
_DM_COPIES = 0x100
_DM_FORMNAME = 0x10000
_DMPAPER_USER = 256
_SRCCOPY = 0x00CC0020
_PRINT_LOCK = Lock()


def _api(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def _windows_error(action):
    code = ct.get_last_error()
    suffix = f" (Windows {code})" if code else ""
    return LabelPrintError(f"{action}{suffix}.")


class _WindowsPrinter:
    def __init__(self):
        if os.name != "nt":
            raise LabelPrintError("La impresión USB de etiquetas está disponible en Windows.")
        spool = ct.WinDLL("winspool.drv", use_last_error=True)
        gdi = ct.WinDLL("gdi32", use_last_error=True)
        pointer = ct.c_void_p
        dword_pointer = ct.POINTER(win.DWORD)
        self.enum_printers = _api(spool, "EnumPrintersW", win.BOOL, win.DWORD, win.LPWSTR,
                                  win.DWORD, pointer, win.DWORD, dword_pointer, dword_pointer)
        self.open_printer = _api(spool, "OpenPrinterW", win.BOOL, win.LPWSTR, ct.POINTER(win.HANDLE), pointer)
        self.close_printer = _api(spool, "ClosePrinter", win.BOOL, win.HANDLE)
        self.get_job = _api(spool, "GetJobW", win.BOOL, win.HANDLE, win.DWORD, win.DWORD,
                            pointer, win.DWORD, dword_pointer)
        self.document_properties = _api(spool, "DocumentPropertiesW", win.LONG, win.HWND,
                                        win.HANDLE, win.LPWSTR, pointer, pointer, win.DWORD)
        self.create_dc = _api(gdi, "CreateDCW", win.HDC, win.LPCWSTR, win.LPCWSTR, win.LPCWSTR, pointer)
        self.delete_dc = _api(gdi, "DeleteDC", win.BOOL, win.HDC)
        self.device_caps = _api(gdi, "GetDeviceCaps", ct.c_int, win.HDC, ct.c_int)
        self.start_doc = _api(gdi, "StartDocW", ct.c_int, win.HDC, ct.POINTER(_DocInfo))
        self.end_doc = _api(gdi, "EndDoc", ct.c_int, win.HDC)
        self.abort_doc = _api(gdi, "AbortDoc", ct.c_int, win.HDC)
        self.start_page = _api(gdi, "StartPage", ct.c_int, win.HDC)
        self.end_page = _api(gdi, "EndPage", ct.c_int, win.HDC)
        self.draw = _api(gdi, "StretchDIBits", ct.c_int, win.HDC, *([ct.c_int] * 8),
                         pointer, ct.POINTER(_BitmapInfo), win.UINT, win.DWORD)

    def find_printer(self):
        needed = win.DWORD()
        count = win.DWORD()
        self.enum_printers(_PRINTER_ENUM_LOCAL, None, 2, None, 0, ct.byref(needed), ct.byref(count))
        if not needed.value:
            raise LabelPrintError("Windows no encontró una cola local para la NIIMBOT B3S_P.")
        buffer = ct.create_string_buffer(needed.value)
        if not self.enum_printers(_PRINTER_ENUM_LOCAL, None, 2, buffer, len(buffer),
                                  ct.byref(needed), ct.byref(count)):
            raise _windows_error("No se pudieron consultar las impresoras locales")
        printers = (_PrinterInfo * count.value).from_buffer(buffer)
        candidates = [printer for printer in printers
                      if (printer.driver or "").casefold() == "niimbot b3s_p"
                      and re.fullmatch(r"USB[0-9]+", printer.port or "", re.IGNORECASE)]
        if len(candidates) != 1:
            if candidates:
                raise LabelPrintError("Windows tiene más de una cola USB de la NIIMBOT B3S_P. Usá una sola cola para el puesto.")
            raise LabelPrintError("No se encontró la NIIMBOT B3S_P con su controlador USB de Windows.")
        printer = candidates[0]
        if printer.status & _ATTENTION_STATUS or printer.attributes & _PRINTER_ATTRIBUTE_WORK_OFFLINE:
            raise LabelPrintError(f"Windows indica que {printer.name} requiere atención. Revisá el cable y el rollo.")
        return printer.name, printer.port

    @contextmanager
    def opened_queue(self, name):
        handle = win.HANDLE()
        if not self.open_printer(name, ct.byref(handle), None):
            raise _windows_error("No se pudo abrir la cola USB")
        try:
            yield handle
        finally:
            self.close_printer(handle)

    def paper_mode(self, name, width_mm, height_mm):
        with self.opened_queue(name) as handle:
            size = self.document_properties(None, handle, name, None, None, 0)
            if size < ct.sizeof(_PrintMode):
                raise _windows_error("El controlador no devolvió una configuración de papel válida")
            request = ct.create_string_buffer(size)
            if self.document_properties(None, handle, name, request, None, _DM_OUT_BUFFER) != 1:
                raise _windows_error("No se pudo leer la configuración de la impresora")
            mode = _PrintMode.from_buffer(request)
            mode.fields = (mode.fields & ~_DM_FORMNAME) | (
                _DM_ORIENTATION | _DM_PAPERSIZE | _DM_PAPERLENGTH | _DM_PAPERWIDTH | _DM_SCALE | _DM_COPIES
            )
            mode.form = ""
            mode.orientation, mode.paper, mode.scale, mode.copies = 1, _DMPAPER_USER, 100, 1
            mode.width, mode.length = width_mm * 10, height_mm * 10
            merged = ct.create_string_buffer(size)
            if self.document_properties(None, handle, name, merged, request, _DM_IN_BUFFER | _DM_OUT_BUFFER) != 1:
                raise _windows_error("El controlador rechazó el tamaño de etiqueta")
            if _PrintMode.from_buffer(merged).copies != 1:
                raise LabelPrintError("El controlador no respetó una copia por página.")
            return merged

    def send(self, name, port, dimensions, images, progress=None):
        mode = self.paper_mode(name, *dimensions)
        dc = self.create_dc("WINSPOOL", name, port, mode)
        if not dc:
            raise _windows_error("No se pudo preparar el trabajo de impresión")
        try:
            width, height = images[0][0].size
            # Área imprimible, resolución, tamaño físico y desplazamientos (pares X/Y).
            plane = tuple(self.device_caps(dc, index) for index in (8, 10, 88, 90, 110, 111, 112, 113))
            if plane != (width, height, DPI, DPI, width, height, 0, 0):
                raise LabelPrintError(f"Windows no habilitó el área de impresión de {dimensions[0]} × {dimensions[1]} mm a {DPI} dpi.")
            with self.opened_queue(name) as handle:
                return self.send_pages(dc, handle, name, images, width, height, progress)
        finally:
            self.delete_dc(dc)

    def send_pages(self, dc, handle, name, images, width, height, progress=None):
        info = _BitmapInfo(ct.sizeof(_BitmapInfo), width, -height, 1, 24, 0)
        stride = (width * 3 + 3) // 4 * 4
        total = sum(copies for _, copies in images)
        job_ids = []
        try:
            for index, (image, copies) in enumerate(images):
                pixels = image.convert("RGB").tobytes("raw", "BGR", stride, 1)
                for _ in range(copies):
                    if progress is not None:
                        progress(index, False)
                    # La B3S_P presentó una franja corrupta en un documento de varias páginas.
                    job_id = self.send_page(dc, info, pixels, width, height)
                    job_ids.append(job_id)
                    self.wait_for_job(handle, job_id)
                    if progress is not None:
                        progress(index, True)
        except Exception as error:
            raise LabelPrintError(f"Windows recibió {len(job_ids)} de {total} etiquetas. {error} "
                                  "Revisá el papel y la cola de Windows antes de reenviar.") from error
        return PrintReceipt(name, tuple(job_ids))

    def send_page(self, dc, info, pixels, width, height):
        document = _DocInfo(ct.sizeof(_DocInfo), "Mostral - Etiquetas", None, None, 0)
        job_id = self.start_doc(dc, ct.byref(document))
        if job_id <= 0:
            raise _windows_error("Windows no inició el trabajo de etiquetas")
        try:
            if self.start_page(dc) <= 0:
                raise _windows_error("Windows no inició la etiqueta")
            lines = self.draw(dc, 0, 0, width, height, 0, 0, width, height, pixels, ct.byref(info), 0, _SRCCOPY)
            if lines != height:
                raise _windows_error("Windows no dibujó la etiqueta completa")
            if self.end_page(dc) <= 0:
                raise _windows_error("Windows no cerró la etiqueta")
            if self.end_doc(dc) <= 0:
                raise _windows_error("Windows no cerró el trabajo de la etiqueta")
        except Exception as error:
            self.abort_doc(dc)
            raise LabelPrintError(f"Trabajo {job_id}: {error}") from error
        return job_id

    def job_status(self, handle, job_id):
        needed = win.DWORD()
        self.get_job(handle, job_id, 1, None, 0, ct.byref(needed))
        if needed.value:
            buffer = ct.create_string_buffer(needed.value)
            if self.get_job(handle, job_id, 1, buffer, len(buffer), ct.byref(needed)):
                return _JobInfo.from_buffer(buffer).status
        if ct.get_last_error() in _JOB_NOT_FOUND:
            return None
        raise _windows_error(f"No se pudo consultar el trabajo {job_id}")

    def wait_for_job(self, handle, job_id):
        deadline = monotonic() + _SPOOL_TIMEOUT_SECONDS
        while True:
            status = self.job_status(handle, job_id)
            if status is None or status & _JOB_SENT:
                return
            if status & _JOB_NEEDS_ATTENTION:
                raise LabelPrintError(f"El trabajo {job_id} requiere atención en la cola de Windows.")
            if monotonic() >= deadline:
                raise LabelPrintError(f"El trabajo {job_id} sigue pendiente en Windows.")
            sleep(0.2)


def print_label_batch(rows, width_mm, height_mm, *, connection="USB", on_progress=None):
    """Envía el lote. on_progress(fila, confirmada) se llama antes de cada copia y al confirmarla."""
    if not _PRINT_LOCK.acquire(blocking=False):
        raise LabelPrintError("Ya hay un lote de etiquetas en preparación.")
    try:
        labels = list(iter_label_images(rows, width_mm, height_mm))
        images = [(image, row["copies"]) for row, image in labels]
        progress = None
        if on_progress is not None:
            def progress(index, confirmed):
                on_progress(labels[index][0], confirmed)
        if connection == "Bluetooth":
            try:
                name, copies = send_bluetooth(images, progress)
            except BluetoothPrintError as exc:
                raise LabelPrintError(str(exc)) from exc
            return PrintReceipt(name, (), copies)
        if connection != "USB":
            raise LabelPrintError("Elegí USB o Bluetooth para imprimir.")
        printer = _WindowsPrinter()
        name, port = printer.find_printer()
        return printer.send(name, port, (width_mm, height_mm), images, progress)
    finally:
        _PRINT_LOCK.release()
