"""Impresión directa en la NIIMBOT B3S_P emparejada por Bluetooth clásico."""

import ctypes as ct
import re
import select
import socket
import struct
from ctypes import wintypes as win
from itertools import groupby
from time import monotonic, sleep
from uuid import UUID


class BluetoothPrintError(RuntimeError):
    pass


_MODEL_NAME = re.compile(r"(?:NIIMBOT[ _-]+)?B3S[ _-]+P(?:$|[ _-])", re.IGNORECASE)
_MODEL_ID = b"\x01\x10"
_SPP = UUID("00001101-0000-1000-8000-00805f9b34fb")
_FRAME_START = b"\x55\x55"
_FRAME_END = b"\xaa\xaa"
_REPLY_TIMEOUT = 5
_PRINT_TIMEOUT = 25


class _DeviceSearch(ct.Structure):
    _fields_ = [
        ("size", win.DWORD), ("authenticated", win.BOOL), ("remembered", win.BOOL),
        ("unknown", win.BOOL), ("connected", win.BOOL), ("inquire", win.BOOL),
        ("timeout", ct.c_ubyte), ("radio", win.HANDLE),
    ]


class _DeviceInfo(ct.Structure):
    _fields_ = [
        ("size", win.DWORD), ("address", ct.c_uint64), ("device_class", win.DWORD),
        ("connected", win.BOOL), ("remembered", win.BOOL), ("authenticated", win.BOOL),
        ("last_seen", win.WORD * 8), ("last_used", win.WORD * 8), ("name", win.WCHAR * 248),
    ]


def _find_paired_printer():
    if not hasattr(socket, "AF_BLUETOOTH") or not hasattr(ct, "WinDLL"):
        raise BluetoothPrintError("La impresión Bluetooth está disponible en Windows.")
    api = ct.WinDLL("bthprops.cpl", use_last_error=True)
    find_first = api.BluetoothFindFirstDevice
    find_first.argtypes = (ct.POINTER(_DeviceSearch), ct.POINTER(_DeviceInfo))
    find_first.restype = win.HANDLE
    find_next = api.BluetoothFindNextDevice
    find_next.argtypes = (win.HANDLE, ct.POINTER(_DeviceInfo))
    find_next.restype = win.BOOL
    close = api.BluetoothFindDeviceClose
    close.argtypes = (win.HANDLE,)
    close.restype = win.BOOL

    search = _DeviceSearch(ct.sizeof(_DeviceSearch), 1, 1, 0, 1, 0, 0, None)
    info = _DeviceInfo()
    info.size = ct.sizeof(info)
    handle = find_first(ct.byref(search), ct.byref(info))
    devices = {}
    if handle:
        try:
            while True:
                if info.authenticated and _MODEL_NAME.match(info.name):
                    devices[info.address] = info.name
                if not find_next(handle, ct.byref(info)):
                    break
        finally:
            close(handle)
    elif (code := ct.get_last_error()) not in (1168, 259):  # Windows no tiene dispositivos que enumerar.
        raise BluetoothPrintError(f"Windows no pudo consultar Bluetooth (código {code}).")

    if not devices:
        raise BluetoothPrintError("Emparejá la NIIMBOT B3S_P en la configuración Bluetooth de Windows.")
    if len(devices) > 1:
        raise BluetoothPrintError("Windows tiene más de una B3S_P emparejada. Dejá emparejada la impresora del puesto.")
    return next(iter(devices.items()))


def _connect_spp(sock, address):
    # Indicamos el UUID en SOCKADDR_BTH para que Windows resuelva el canal RFCOMM por SDP.
    remote = struct.pack("<HQ16sI", socket.AF_BLUETOOTH, address, _SPP.bytes_le, 0)
    winsock = ct.WinDLL("ws2_32")
    connect = winsock.connect
    connect.argtypes = (ct.c_size_t, ct.c_char_p, ct.c_int)
    connect.restype = ct.c_int
    sock.setblocking(False)
    if connect(sock.fileno(), remote, len(remote)) != 0:
        code = winsock.WSAGetLastError()
        if code not in (10035, 10036):  # Winsock inició una conexión no bloqueante.
            raise ct.WinError(code)
        _, writable, failed = select.select([], [sock], [sock], 12)
        if not writable and not failed:
            raise TimeoutError("RFCOMM SPP sin respuesta en 12 segundos")
        code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if code:
            raise ct.WinError(code)
    sock.settimeout(_REPLY_TIMEOUT)


def _frame(command, data):
    checksum = command ^ len(data)
    for byte in data:
        checksum ^= byte
    return _FRAME_START + bytes((command, len(data))) + data + bytes((checksum,)) + _FRAME_END


def _raster_packets(image):
    # La impresora recibe filas desde arriba, con un bit en 1 por cada punto negro.
    width, height = image.size
    stride = (width + 7) // 8
    raster = image.tobytes()
    tail_mask = (0xFF << (-width % 8)) & 0xFF
    rows = (raster[offset:offset + stride] for offset in range(0, height * stride, stride))
    line = 0
    for row, same_rows in groupby(rows):
        count = sum(1 for _ in same_rows)
        ink = bytes(value ^ 0xFF for value in row[:-1]) + bytes(((row[-1] ^ 0xFF) & tail_mask,))
        dots = sum(value.bit_count() for value in ink)
        while count:
            repeats = min(count, 255)
            position = struct.pack(">H", line)
            if dots:
                # Para este modelo, los tres bytes de densidad llevan 0 y el total en little-endian.
                yield _frame(0x85, position + struct.pack("<BHB", 0, dots, repeats) + ink)
            else:
                yield _frame(0x84, position + bytes((repeats,)))
            count -= repeats
            line += repeats


class _Niimbot:
    # Perfil B1 de NiimBlueLib para B3S_P (modelo 272). Cada copia es un trabajo completo.
    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def receive(self, expected, deadline):
        while True:
            start = self.buffer.find(_FRAME_START)
            if start == -1:
                self.buffer[:] = b"\x55" if self.buffer.endswith(b"\x55") else b""
            elif start:
                del self.buffer[:start]
            if len(self.buffer) >= 4:
                end = self.buffer[3] + 7
                if len(self.buffer) >= end:
                    command = self.buffer[2]
                    data = bytes(self.buffer[4:end - 3])
                    if self.buffer[:end] != _frame(command, data):
                        del self.buffer[0]
                        continue
                    del self.buffer[:end]
                    if command in (0x00, 0xDB):
                        raise BluetoothPrintError(f"La NIIMBOT respondió con error 0x{command:02X} ({data.hex(' ')}).")
                    if command == expected:
                        return data
                    continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(1024)
            if not chunk:
                raise BluetoothPrintError("Se interrumpió la conexión Bluetooth.")
            self.buffer.extend(chunk)

    def request(self, command, expected, action, data=b"\x01", deadline=None):
        self.sock.settimeout(_REPLY_TIMEOUT)
        packet = _frame(command, data)
        # El saludo tiene un byte adicional fuera del marco regular.
        self.sock.sendall(b"\x03" + packet if command == 0xC1 else packet)
        try:
            limit = monotonic() + _REPLY_TIMEOUT
            return self.receive(expected, limit if deadline is None else min(deadline, limit))
        except TimeoutError as exc:
            raise BluetoothPrintError(f"La NIIMBOT no respondió al {action} (0x{command:02X}).") from exc

    def identify(self):
        reply = self.request(0xC1, 0xC2, "abrir la sesión Bluetooth")
        if not reply or reply[0] not in (1, 2, 3):
            raise BluetoothPrintError("La NIIMBOT rechazó la sesión Bluetooth.")
        if self.request(0x40, 0x48, "leer el modelo", b"\x08") != _MODEL_ID:
            raise BluetoothPrintError("El dispositivo Bluetooth no se identificó como NIIMBOT B3S_P.")

    def print_page(self, size, raster):
        width, height = size
        self.request(0x01, 0x02, "iniciar el trabajo", b"\x00\x01\x00\x00\x00\x00\x00")
        self.request(0x03, 0x04, "abrir la etiqueta")
        self.request(0x13, 0x14, "fijar el tamaño", struct.pack(">HHH", height, width, 1))
        self.sock.settimeout(_REPLY_TIMEOUT)
        for packet in raster:
            self.sock.sendall(packet)
            sleep(0.01)  # Espacia las filas para que la impresora pueda consumir el raster.
        self.request(0xE3, 0xE4, "cerrar la etiqueta")
        self.wait_for_page()
        if self.request(0xF3, 0xF4, "finalizar el trabajo") != b"\x01":
            raise BluetoothPrintError("La NIIMBOT no confirmó el fin del trabajo.")

    def wait_for_page(self):
        deadline = monotonic() + _PRINT_TIMEOUT
        while monotonic() < deadline:
            sleep(0.3)
            status = self.request(0xA3, 0xB3, "consultar el avance", deadline=deadline)
            if len(status) < 4:
                raise BluetoothPrintError("La NIIMBOT devolvió un estado de impresión incompleto.")
            if len(status) == 10 and status[6]:
                raise BluetoothPrintError(f"La NIIMBOT informó un error de impresión ({status[6]}).")
            if int.from_bytes(status[:2], "big") == 1:
                return
        raise BluetoothPrintError("La NIIMBOT no confirmó el avance de la etiqueta en 25 segundos.")


def send_bluetooth(images, progress=None):
    # progress(índice, confirmada) avisa antes de enviar cada copia y cuando la impresora la confirma.
    # El protocolo trabaja con anchos redondeados a bytes, sin escalar el diseño.
    pages = [
        (((image.width + 7) // 8 * 8, image.height), tuple(_raster_packets(image)), copies)
        for image, copies in images
    ]
    total = sum(copies for _, _, copies in pages)
    address, name = _find_paired_printer()
    confirmed = 0
    try:
        with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM) as sock:
            _connect_spp(sock, address)
            printer = _Niimbot(sock)
            printer.identify()
            printer.request(0x21, 0x31, "ajustar la densidad", b"\x03")
            printer.request(0x23, 0x33, "seleccionar el rollo con huecos")
            for index, (size, raster, copies) in enumerate(pages):
                for _ in range(copies):
                    if progress is not None:
                        progress(index, False)
                    printer.print_page(size, raster)
                    confirmed += 1
                    if progress is not None:
                        progress(index, True)
    except (OSError, BluetoothPrintError) as exc:
        detail = str(exc).rstrip(".")
        raise BluetoothPrintError(f"{name} confirmó {confirmed} de {total} etiquetas por Bluetooth. {detail}. "
                                  "Revisá el rollo antes de reenviar el lote.") from exc
    return name, confirmed
