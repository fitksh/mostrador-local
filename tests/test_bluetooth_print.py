import socket
import unittest
from collections import deque
from unittest.mock import patch

from PIL import Image

from mostrador.bluetooth_print import _frame, _raster_packets
from mostrador.windows_print import LabelPrintError, PrintReceipt, print_label_batch


PRINTER = "B3S_P de prueba"


def product(name, copies):
    return {"name": name, "copies": copies, "price_ars": 2600, "sale_unit": "kg", "plu": 759}


class PrinterSocket:
    """Simula un flujo RFCOMM, que puede agrupar o dividir los marcos de respuesta."""

    def __init__(self, *, fail_on_copy=None, model=b"\x01\x10"):
        self.fail_on_copy = fail_on_copy
        self.model = model
        self.pending = deque()
        self.commands = []
        self.started = 0

    def settimeout(self, _seconds):
        pass

    def sendall(self, packet):
        if packet.startswith(b"\x03"):
            packet = packet[1:]
        command = packet[2]
        payload = packet[4:-3]
        self.commands.append((command, payload))
        if command == 0x01:
            self.started += 1
        if command == 0xE3 and self.started == self.fail_on_copy:
            self.pending.append(_frame(0xDB, b"\x06"))
            return
        replies = {
            0xC1: (0xC2, b"\x03"), 0x40: (0x48, self.model),
            0x21: (0x31, b"\x01"), 0x23: (0x33, b"\x01"),
            0x01: (0x02, b"\x01"), 0x03: (0x04, b"\x01"), 0x13: (0x14, b"\x01"),
            0xE3: (0xE4, b"\x01"), 0xA3: (0xB3, b"\x00\x01\x64\x64"), 0xF3: (0xF4, b"\x01"),
        }
        if command in replies:
            reply = _frame(*replies[command])
            self.pending.extend((reply[:1], reply[1:]))

    def recv(self, _length):
        return self.pending.popleft()


class BluetoothPrintTests(unittest.TestCase):
    def print_with(self, endpoint, rows, on_progress=None):
        # La constante RFCOMM puede no existir en un host de pruebas sin Bluetooth.
        with (patch.object(socket, "BTPROTO_RFCOMM", 3, create=True),
              patch.object(socket, "AF_BLUETOOTH", 32, create=True),
              patch("mostrador.bluetooth_print.socket.socket") as socket_factory,
              patch("mostrador.bluetooth_print._find_paired_printer", return_value=(123, PRINTER)),
              patch("mostrador.bluetooth_print._connect_spp"),
              patch("mostrador.bluetooth_print.sleep")):
            socket_factory.return_value.__enter__.return_value = endpoint
            return print_label_batch(rows, 70, 40, connection="Bluetooth", on_progress=on_progress)

    def test_raster_preserves_top_direction_and_white_padding(self):
        image = Image.new("1", (9, 258), 255)
        image.putpixel((0, 0), 0)
        image.putpixel((8, 0), 0)
        image.putpixel((2, 257), 0)
        self.assertEqual(list(_raster_packets(image)), [
            _frame(0x85, b"\x00\x00\x00\x02\x00\x01\x80\x80"),
            _frame(0x84, b"\x00\x01\xff"),
            _frame(0x84, b"\x01\x00\x01"),
            _frame(0x85, b"\x01\x01\x00\x01\x00\x01\x20\x00"),
        ])

    def test_mixed_batch_sends_one_job_per_copy_and_waits_for_the_printer(self):
        endpoint = PrinterSocket()
        rows = [product("Crema", 1), product("Rocklets", 2), product("Excluido", 0)]
        self.assertEqual(self.print_with(endpoint, rows), PrintReceipt(PRINTER, (), 3))
        self.assertEqual([row["copies"] for row in rows], [1, 2, 0])
        cycles = [command for command, _ in endpoint.commands if command in (0x01, 0xE3, 0xA3, 0xF3)]
        self.assertEqual(cycles, [0x01, 0xE3, 0xA3, 0xF3] * 3)
        sizes = [data for command, data in endpoint.commands if command == 0x13]
        self.assertEqual(sizes, [b"\x01\x40\x02\x30\x00\x01"] * 3)

    def test_error_in_second_copy_reports_partial_batch_and_stops(self):
        endpoint = PrinterSocket(fail_on_copy=2)
        with self.assertRaisesRegex(LabelPrintError, "1 de 3 etiquetas.*0xDB.*Revisá el rollo"):
            self.print_with(endpoint, [product("Rocklets", 3)])
        self.assertEqual(endpoint.started, 2)

    def test_progress_names_each_copy_and_stops_at_the_failed_one(self):
        events = []
        rows = [product("Crema", 1), product("Excluido", 0), product("Rocklets", 2), product("Ajo", 1)]
        with self.assertRaises(LabelPrintError):
            self.print_with(PrinterSocket(fail_on_copy=3), rows,
                            on_progress=lambda row, confirmed: events.append((row["name"], confirmed)))
        self.assertEqual(events, [("Crema", False), ("Crema", True), ("Rocklets", False),
                                  ("Rocklets", True), ("Rocklets", False)])

    def test_wrong_model_never_starts_a_job(self):
        endpoint = PrinterSocket(model=b"\x01\x06")
        with self.assertRaisesRegex(LabelPrintError, "no se identificó como NIIMBOT B3S_P"):
            self.print_with(endpoint, [product("Crema", 1)])
        self.assertEqual(endpoint.started, 0)
