import hashlib
import json
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import URLError

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mostrador.branding import APP_NAME, LEGACY_NAME, profile_directory
from mostrador.install_update import launch_update
from mostrador.release_signing import sign_release
from mostrador.updates import (
    CACHE_NAME, CONFIG_NAME, INSTALL_MODE, PAGES_URL, PRODUCTION_CHANNEL_URL, PRODUCTION_PUBLIC_KEY,
    UPDATE_LOG_NAME, Release, UpdateChannel, UpdateError, version_key,
)


class Response(BytesIO):
    status = 200


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.key = Ed25519PrivateKey.generate()
        self.binary = b"installer fixture"
        (self.directory / CONFIG_NAME).write_text(json.dumps({
            "url": "https://updates.example.test/windows",
            "public_key": self.key.public_key().public_bytes_raw().hex(),
        }), encoding="utf-8")
        self.channel = UpdateChannel(self.directory, "0.4.9")
        self.channel.opener = Mock()

    def manifest(self, version="0.4.10", *, executable="MostradorLocal"):
        return {
            "schema": 1, "version": version, "tag": f"v{version}", "commit": "a" * 40, "platform": "windows-x64",
            "installer": {
                "filename": f"{executable}-{version}-windows-x64.exe",
                "size": len(self.binary), "sha256": hashlib.sha256(self.binary).hexdigest(),
            },
        }

    def sign(self, version="0.4.10", *, key=None, mode=None, executable="MostradorLocal"):
        manifest = self.manifest(version, executable=executable)
        if mode is not None:
            manifest["install_mode"] = mode
        source = self.directory / "manifest.json"
        source.write_text(json.dumps(manifest), encoding="utf-8")
        (self.directory / manifest["installer"]["filename"]).write_bytes(self.binary)
        index = sign_release(source, key or self.key, "Corrección de búsqueda")
        return index.read_bytes()

    def test_signed_channel_accepts_the_new_and_legacy_installer_names(self):
        for executable in (APP_NAME, "MostradorLocal"):
            with self.subTest(executable=executable):
                release = self.channel.verify_index(self.sign("0.5.4", mode=INSTALL_MODE, executable=executable))
                self.assertEqual(release.filename, f"{executable}-0.5.4-windows-x64.exe")
                self.assertEqual(release.install_mode, INSTALL_MODE)

    def test_new_installation_checks_the_official_channel_without_configuration(self):
        directory = self.directory / "updates"
        public = self.key.public_key().public_bytes_raw().hex()
        with patch("mostrador.updates.PRODUCTION_PUBLIC_KEY", public):
            channel = UpdateChannel(directory, "0.4.9")
        channel.opener = Mock()
        channel.opener.open.return_value = Response(self.sign())
        self.assertEqual(channel.check().version, "0.4.10")
        self.assertEqual(channel.opener.open.call_args.args[0].full_url, PRODUCTION_CHANNEL_URL + "latest.json")
        self.assertTrue((directory / CACHE_NAME).is_file())
        self.assertFalse((directory / CONFIG_NAME).exists())

    def test_old_official_configuration_uses_the_public_key_bundled_with_the_app(self):
        (self.directory / CONFIG_NAME).write_text(json.dumps({
            "url": PAGES_URL.rstrip("/"), "public_key": self.key.public_key().public_bytes_raw().hex(),
        }), encoding="utf-8")
        channel = UpdateChannel(self.directory, "0.5.7")
        self.assertEqual(channel.base_url, PRODUCTION_CHANNEL_URL)
        self.assertEqual(channel.key.public_bytes_raw().hex(), PRODUCTION_PUBLIC_KEY)
        with self.assertRaisesRegex(UpdateError, "firma"):
            channel.verify_index(self.sign("0.5.8"))

    def test_existing_windows_catalog_keeps_its_profile_and_channel(self):
        self.assertEqual(profile_directory(self.directory), self.directory / APP_NAME)
        legacy = self.directory / LEGACY_NAME
        (legacy / "datos").mkdir(parents=True)
        (legacy / "datos" / "catalogo.sqlite3").touch()
        self.assertEqual(profile_directory(self.directory), legacy)

    def test_only_recognized_installation_mode_survives_signature_verification(self):
        for mode in (INSTALL_MODE, "future-updater", None):
            with self.subTest(mode=mode):
                release = self.channel.verify_index(self.sign(mode=mode))
                self.assertEqual(release.install_mode, INSTALL_MODE if mode == INSTALL_MODE else None)

    @unittest.skipUnless(sys.platform == "win32", "La instalación usa archivos con bloqueo de Windows.")
    def test_changed_download_cannot_trigger_backup_or_launch(self):
        release = self.channel.verify_index(self.sign(mode=INSTALL_MODE))
        self.channel.opener.open.return_value = Response(self.binary)
        prepared = self.channel.download(release, Mock())
        prepared.write_bytes(b"x" * len(self.binary))
        catalog = Mock()
        with patch("mostrador.install_update.handoff") as handoff, self.assertRaisesRegex(UpdateError, "cambió"):
            launch_update(self.directory, catalog, self.directory, release, "0.4.9")
        handoff.assert_not_called()
        catalog.backup.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "La instalación usa archivos con bloqueo de Windows.")
    def test_backup_must_succeed_before_handoff(self):
        release = self.channel.verify_index(self.sign(mode=INSTALL_MODE))
        self.channel.opener.open.return_value = Response(self.binary)
        prepared = self.channel.download(release, Mock())
        catalog = Mock()
        catalog.backup.side_effect = OSError("disk full")
        with patch("mostrador.install_update.handoff") as handoff:
            with self.assertRaisesRegex(UpdateError, "respaldo"):
                launch_update(self.directory, catalog, self.directory, release, "0.4.9")
            handoff.assert_not_called()
            catalog.backup.side_effect = None
            launch_update(self.directory, catalog, self.directory, release, "0.4.9")
            handoff.assert_called_once_with(self.directory, prepared)
        backup = catalog.backup.call_args
        self.assertEqual(backup.args[0].name, "catalogo.sqlite3")
        self.assertEqual(backup.kwargs, {"verify": True})
        log = (self.directory / UPDATE_LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("No se pudo verificar el respaldo", log)
        self.assertIn("El instalador de 0.4.10 confirmó que recibió el control.", log)
        self.assertNotIn("disk full", log)

    @unittest.skipUnless(sys.platform == "win32", "La instalación usa archivos con bloqueo de Windows.")
    def test_long_windows_profile_can_download_and_open_the_verified_installer(self):
        release = self.channel.verify_index(self.sign(mode=INSTALL_MODE))
        directory = self.directory / ("perfil".ljust(190 - len(str(self.directory)) - 1, "x"))
        legacy = directory / "preparadas" / release.sha256 / release.filename
        self.assertGreaterEqual(len(str(legacy)), 260)
        self.channel.directory = directory
        self.channel.opener.open.return_value = Response(self.binary)

        prepared = self.channel.download(release, Mock())

        self.assertLess(len(str(prepared)), 260)
        self.assertTrue(release.matches(prepared))
        with patch("mostrador.install_update.handoff") as handoff:
            launch_update(self.directory, Mock(), directory, release, "0.4.9")
        handoff.assert_called_once_with(self.directory, prepared)

    def test_signed_release_can_be_checked_and_downloaded_with_progress(self):
        index = self.sign()
        self.channel.opener.open.side_effect = [Response(index), Response(self.binary)]
        offered = self.channel.check()
        self.assertEqual(offered.version, "0.4.10")
        self.assertEqual(offered.notes, "Corrección de búsqueda")
        progress = Mock()
        prepared = self.channel.download(offered, progress)
        self.assertTrue(offered.matches(prepared))
        self.assertEqual(prepared.read_bytes(), self.binary)
        progress.assert_called_once_with(len(self.binary), len(self.binary))
        self.assertEqual(self.channel.check(), offered)
        self.assertEqual(self.channel.download(offered, Mock()), prepared)
        log = (self.directory / UPDATE_LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("Descarga de 0.4.10 verificada", log)
        self.assertIn("Instalador 0.4.10 ya descargado y verificado", log)
        self.assertEqual([call.args[0].full_url for call in self.channel.opener.open.call_args_list], [
            "https://updates.example.test/windows/latest.json",
            f"https://updates.example.test/windows/v0.4.10/{offered.filename}",
        ])

    def test_signature_rejects_wrong_key_and_modified_payload(self):
        wrong_key = self.sign(key=Ed25519PrivateKey.generate())
        with self.assertRaisesRegex(UpdateError, "firma"):
            self.channel.verify_index(wrong_key)
        data = json.loads(self.sign())
        encoded = data["manifest"]
        data["manifest"] = ("A" if encoded[0] != "A" else "B") + encoded[1:]
        with self.assertRaisesRegex(UpdateError, "firma"):
            self.channel.verify_index(json.dumps(data).encode("ascii"))

    def test_checks_only_stable_newer_versions(self):
        equal, lower = self.sign("0.4.9"), self.sign("0.4.8")
        self.channel.opener.open.side_effect = [Response(lower), Response(equal)]
        self.assertIsNone(self.channel.check())
        self.assertIsNone(self.channel.check(refresh=True))
        self.assertGreater(version_key("0.4.10"), version_key("0.4.9"))
        for value in ("0.4.11-rc.1", "00.4.11", "0.4.11+unstable", True):
            with self.subTest(value=value), self.assertRaises(UpdateError):
                version_key(value)

    def test_fetched_manifest_cannot_downgrade_cached_release(self):
        previous = self.sign("0.4.10")
        stale = self.sign("0.4.9")
        self.channel.opener.open.side_effect = [Response(previous), Response(stale)]
        self.channel.check()
        with self.assertRaisesRegex(UpdateError, "anterior"):
            self.channel.check(refresh=True)
        self.assertEqual((self.directory / CACHE_NAME).read_bytes(), previous)

    def test_invalid_manifest_fields_are_rejected(self):
        for key, value in [
            ("platform", "windows-arm64"), ("schema", True), ("tag", "v9.9.9"), ("commit", "head"),
            ("installer", {"filename": "../bad.exe", "size": 1, "sha256": "a" * 64}),
        ]:
            manifest = self.manifest()
            manifest[key] = value
            with self.subTest(key=key), self.assertRaises(UpdateError):
                Release.from_manifest(json.dumps(manifest).encode("utf-8"))

    def test_cache_is_reverified_and_unavailable_channel_retries_once(self):
        (self.directory / CACHE_NAME).write_bytes(self.sign(key=Ed25519PrivateKey.generate()))
        self.channel.opener.open.side_effect = URLError("no network")
        with self.assertRaisesRegex(UpdateError, "consultar"):
            self.channel.check()
        self.assertEqual(self.channel.opener.open.call_count, 2)

    def test_channel_queries_are_logged_without_urls(self):
        offered, current = self.sign("0.4.10"), self.sign("0.4.9")
        self.channel.opener.open.side_effect = [Response(current), Response(offered)]
        self.assertIsNone(self.channel.check())
        self.assertIsNone(self.channel.check())  # Fresh cache: no query and no log line.
        self.assertEqual(self.channel.check(refresh=True).version, "0.4.10")
        self.channel.opener.open.side_effect = URLError("https://updates.example.test/secreto")
        with self.assertRaises(UpdateError):
            self.channel.check(refresh=True)
        lines = (self.directory / UPDATE_LOG_NAME).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("Consulta automática del canal: 0.4.9 instalada, al día (canal 0.4.9).", lines[0])
        self.assertIn("Consulta manual del canal: 0.4.9 instalada, 0.4.10 disponible.", lines[1])
        self.assertIn("Consulta manual del canal fallida con 0.4.9 instalada: "
                      "No se pudo consultar el canal de actualizaciones. (URLError)", lines[2])
        self.assertNotIn("example.test", "\n".join(lines))

    def test_rejected_channel_response_is_logged(self):
        self.channel.opener.open.return_value = Response(self.sign(key=Ed25519PrivateKey.generate()))
        with self.assertRaisesRegex(UpdateError, "firma"):
            self.channel.check()
        log = (self.directory / UPDATE_LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("Consulta automática del canal fallida con 0.4.9 instalada: La firma del manifiesto no es válida.", log)

    def test_bad_and_interrupted_downloads_leave_no_installer_or_partial_file(self):
        offered = self.channel.verify_index(self.sign())
        for data in (self.binary[:-1], b"x" * len(self.binary), self.binary + b"x"):
            self.channel.opener.open.return_value = Response(data)
            with self.subTest(data=data), self.assertRaises(UpdateError):
                self.channel.download(offered, Mock())
        with patch.object(self.channel, "blocks") as blocks:
            def interrupted():
                yield b"partial"
                raise ConnectionResetError("connection interrupted")
            blocks.return_value = interrupted()
            with self.assertRaisesRegex(UpdateError, "completo"):
                self.channel.download(offered, Mock())
        self.assertFalse(any(path.is_file() for path in (self.directory / "preparadas").rglob("*")))

    def test_reports_missing_space_without_downloading(self):
        offered = self.channel.verify_index(self.sign())
        with patch("mostrador.updates.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(UpdateError, "espacio"):
                self.channel.download(offered, Mock())
        self.channel.opener.open.assert_not_called()

    def test_download_records_windows_error_code_without_the_error_message(self):
        offered = self.channel.verify_index(self.sign())
        error = OSError("ruta privada del perfil")
        error.winerror = 206
        with patch("mostrador.updates.staged_file", side_effect=error):
            with self.assertRaisesRegex(UpdateError, "No se pudo guardar"):
                self.channel.download(offered, Mock())
        log = (self.directory / UPDATE_LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("Descarga de 0.4.10 fallida (OSError 206)", log)
        self.assertNotIn("ruta privada", log)

    def test_unavailable_log_does_not_stop_download(self):
        offered = self.channel.verify_index(self.sign())
        (self.directory / UPDATE_LOG_NAME).mkdir()
        self.channel.opener.open.return_value = Response(self.binary)
        self.assertTrue(offered.matches(self.channel.download(offered, Mock())))

    def test_publisher_rejects_installer_that_does_not_match_build_manifest(self):
        self.sign()
        manifest = self.manifest()
        (self.directory / manifest["installer"]["filename"]).write_bytes(b"wrong binary")
        with self.assertRaisesRegex(UpdateError, "no coincide"):
            sign_release(self.directory / "manifest.json", self.key)

    def test_only_direct_https_configuration_is_allowed(self):
        for url in ("http://example.test", "https://user@example.test", "https://example.test?access=secret"):
            (self.directory / CONFIG_NAME).write_text(json.dumps({
                "url": url, "public_key": self.key.public_key().public_bytes_raw().hex(),
            }), encoding="utf-8")
            with self.subTest(url=url), self.assertRaises(UpdateError):
                UpdateChannel(self.directory, "0.4.9")


if __name__ == "__main__":
    unittest.main()
