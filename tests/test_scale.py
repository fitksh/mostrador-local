import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import serial

from mostrador.scale import (
    READ_TIMEOUT, REOPEN_AFTER, AuraReader, Sample, ScaleCapture, ScaleConfig, ScaleError, SimulatedAura,
    detected_ports, open_serial, read_net_grams,
)


class AuraTest(unittest.TestCase):
    def test_serial_is_opened_with_documented_parameters_and_control_lines_off(self):
        with patch("mostrador.scale.serial.Serial") as driver:
            connection = driver.return_value

            def assert_before_open():
                self.assertEqual(connection.port, "COM17")
                self.assertIs(connection.dtr, False)
                self.assertIs(connection.rts, False)

            connection.open.side_effect = assert_before_open
            self.assertIs(open_serial("COM17"), connection)
            driver.assert_called_once_with(
                baudrate=9600, bytesize=8, parity="N", stopbits=2,
                timeout=READ_TIMEOUT, write_timeout=READ_TIMEOUT, xonxoff=False, rtscts=False, dsrdtr=False,
            )
            connection.open.assert_called_once_with()

    def test_requires_full_frame_and_only_sends_bare_p(self):
        connection = Mock()
        connection.write.return_value = 1
        for frame, grams in ((b"\x0200.410\r", 410), (b"\x0202.000\r", 2000), (b"\x02-00.001\r", -1)):
            connection.reset_mock()
            connection.read_until.return_value = frame
            self.assertEqual(read_net_grams(connection), grams)
            self.assertEqual(connection.mock_calls, [
                call.reset_input_buffer(), call.write(b"P"), call.read_until(b"\r", size=10),
            ])
        for frame in (b"P", b"\x0200.3", b"\x0200.000\n", b"00.300\r", b"\x02+99.000\r"):
            connection.read_until.return_value = frame
            with self.subTest(frame=frame), self.assertRaisesRegex(ScaleError, "Trama"):
                read_net_grams(connection)
        connection.write.return_value = 0
        with self.assertRaisesRegex(ScaleError, "Consulta"):
            read_net_grams(connection)

    def test_simulated_wire_errors_and_reconnection(self):
        simulator = SimulatedAura()
        connect = Mock(return_value=simulator)
        reader = AuraReader(connect)
        self.assertEqual(reader.sample().grams, 0)
        for scenario, message in (("Trama incompleta", "Trama"), ("Sin respuesta", "Tiempo"),
                                  ("Desconectada", "desconectada")):
            simulator.select(scenario)
            sample = reader.sample()
            self.assertIsNone(sample.grams)
            self.assertIn(message, sample.message)
        self.assertIsNone(reader.connection)
        simulator.select("300 g")
        self.assertEqual(reader.sample().grams, 300)
        self.assertEqual(connect.call_count, 2)
        reader.close()
        self.assertIsNone(reader.connection)

    def test_write_timeout_is_reported_and_drops_connection(self):
        connection = Mock()
        connection.write.side_effect = serial.SerialTimeoutException()
        reader = AuraReader(lambda: connection)
        self.assertIn("Tiempo", reader.sample().message)
        connection.close.assert_called_once_with()

    def test_mute_port_is_reopened_without_replugging(self):
        mute, alive = Mock(), Mock()
        for connection in (mute, alive):
            connection.write.return_value = 1
        mute.read_until.return_value = b""
        alive.read_until.return_value = b"\x0200.300\r"
        connect = Mock(side_effect=[mute, alive])
        reader = AuraReader(connect)
        for attempt in range(1, REOPEN_AFTER):
            self.assertIn("Tiempo", reader.sample().message)
        self.assertIn("Reabriendo", reader.sample().message)
        mute.close.assert_called_once_with()
        self.assertEqual(reader.sample().grams, 300)
        self.assertEqual(connect.call_count, 2)

    def test_success_resets_failure_count(self):
        connection = Mock()
        connection.write.return_value = 1
        frames = [b""] * (REOPEN_AFTER - 1) + [b"\x0200.300\r"] + [b""] * (REOPEN_AFTER - 1)
        connection.read_until.side_effect = frames
        reader = AuraReader(lambda: connection)
        for _ in frames:
            reader.sample()
        connection.close.assert_not_called()

    def test_missing_port_lists_detected_ports(self):
        reader = AuraReader(Mock(side_effect=serial.SerialException("could not open port 'COM3'")),
                            lambda: " Puertos detectados: COM4 (USB-SERIAL CH340).")
        sample = reader.sample()
        self.assertIsNone(sample.grams)
        self.assertIn("COM4 (USB-SERIAL CH340)", sample.message)
        self.assertIsNone(reader.connection)

    def test_detected_ports_describes_windows_ports(self):
        ports = [Mock(device="COM4", description="USB-SERIAL CH340 (COM4)"), Mock(device="COM1", description="n/a")]
        with patch("serial.tools.list_ports.comports", return_value=ports):
            self.assertEqual(detected_ports(), " Puertos detectados: COM1, COM4 (USB-SERIAL CH340 (COM4)).")
        with patch("serial.tools.list_ports.comports", return_value=[]):
            self.assertIn("no detecta", detected_ports())

    def test_settings_belong_to_each_profile_and_use_explicit_simulator(self):
        with tempfile.TemporaryDirectory() as directory:
            a = Path(directory) / "balanza.json"
            b = a.with_name("otro-perfil.json")
            self.assertEqual(ScaleConfig.load(a), ScaleConfig())
            a.write_text('{"puerto":" com17 "}', encoding="utf-8-sig")
            self.assertEqual(ScaleConfig.load(a), ScaleConfig(port="COM17"))
            b.write_text('{"modo":"simulador"}', encoding="utf-8")
            self.assertEqual(ScaleConfig.load(b), ScaleConfig(simulation=True))
            for bad in ('{"puerto":"loop://"}', '{"modo":"simulador","puerto":"COM2"}', '{'):
                b.write_text(bad, encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaises(ScaleError):
                    ScaleConfig.load(b)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.capture = ScaleCapture()
        self.clock = 1.0

    def observe(self, *grams):
        for weight in grams:
            self.clock += 0.2
            self.capture.observe(Sample(self.clock, weight, "Sin lectura."))
        return self.capture.available(self.clock)

    def test_only_fresh_positive_consecutive_readings(self):
        self.assertIsNone(self.observe(300, 310, 300, 300))
        self.assertEqual(self.observe(300), 300)
        self.assertIsNone(self.capture.available(self.clock + 0.8))
        self.clock += 1.0
        self.assertIsNone(self.observe(300, 300))
        self.assertEqual(self.observe(300), 300)
        self.assertIsNone(self.observe(None))
        self.assertIsNone(self.observe(300, 300))
        self.assertIsNone(self.observe(-1, -1, -1))
        self.assertIsNone(self.observe(0, 0, 0))

    def test_repeat_and_faults_stay_locked_until_confirmed_unload(self):
        self.assertEqual(self.observe(300, 300, 300), 300)
        self.capture.locked = True
        self.assertIsNone(self.observe(300, 300))
        self.assertIsNone(self.observe(2000, 2000, 2000))
        self.capture.clear()
        self.assertIsNone(self.observe(2000, 2000, 2000))
        self.assertIsNone(self.observe(None, 0, 0, None, 300, 300, 300))
        self.assertIsNone(self.observe(0, 0, 0))
        self.assertEqual(self.observe(300, 300, 300), 300)
