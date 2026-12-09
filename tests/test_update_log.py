import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mostrador import update_log
from mostrador.update_log import LOG_NAME, describe, record


class UpdateLogTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "actualizaciones"

    def test_records_dated_single_line_entries(self):
        record(self.directory, "descarga 0.6.0:\ninicio")
        record(self.directory, "descarga 0.6.0: verificada")
        lines = (self.directory / LOG_NAME).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith(" descarga 0.6.0: inicio"))
        self.assertRegex(lines[1], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d ")

    def test_rotates_when_the_log_reaches_the_limit(self):
        with patch.object(update_log, "LOG_LIMIT", 60):
            record(self.directory, "a" * 30)
            record(self.directory, "b" * 30)
        self.assertIn("a" * 30, (self.directory / (LOG_NAME + ".1")).read_text(encoding="utf-8"))
        self.assertNotIn("a" * 30, (self.directory / LOG_NAME).read_text(encoding="utf-8"))

    def test_logging_failure_never_raises(self):
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        self.directory.write_text("no es una carpeta", encoding="utf-8")
        record(self.directory, "consulta")

    def test_describe_includes_the_underlying_cause(self):
        try:
            try:
                raise FileNotFoundError(2, "No such file or directory")
            except OSError as cause:
                raise ValueError("No se pudo guardar") from cause
        except ValueError as exc:
            text = describe(exc)
        self.assertIn("ValueError: No se pudo guardar", text)
        self.assertIn("causa FileNotFoundError", text)


if __name__ == "__main__":
    unittest.main()
