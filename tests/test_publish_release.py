import hashlib
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mostrador.publish_release import read_package, stage_channel
from mostrador.release_signing import sign_release
from mostrador.updates import INDEX_NAME, INSTALL_MODE, UpdateError, verify_signed_index


class PublishReleaseTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.channel = self.root / "channel"
        self.channel.mkdir()
        self.key = Ed25519PrivateKey.generate()
        previous = self.package("0.5.6", name="MostradorLocal", folder=self.channel / "v0.5.6")
        shutil.move(sign_release(previous / "manifest.json", self.key), self.channel / INDEX_NAME)

    def package(self, version, *, name="Mostral", folder=None, binary=b"fixture installer"):
        folder = folder or self.root / version
        folder.mkdir()
        filename = f"{name}-{version}-windows-x64.exe"
        (folder / filename).write_bytes(binary)
        manifest = {
            "schema": 1, "version": version, "tag": f"v{version}", "commit": "a" * 40,
            "platform": "windows-x64", "install_mode": INSTALL_MODE,
            "installer": {"filename": filename, "size": len(binary), "sha256": hashlib.sha256(binary).hexdigest()},
        }
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return folder

    def test_publish_keeps_legacy_filename_and_is_safe_to_retry(self):
        folder = self.package("0.5.7")
        release, manifest = read_package(folder, "v0.5.7", "a" * 40)
        stage_channel(folder, self.channel, release, manifest, self.key, "Fotos más grandes")
        index = self.channel / INDEX_NAME
        signed = index.read_bytes()
        installed = verify_signed_index(signed, self.key.public_key())
        self.assertEqual(installed.filename, "MostradorLocal-0.5.7-windows-x64.exe")
        self.assertTrue(installed.matches(self.channel / "v0.5.7" / installed.filename))
        self.assertTrue(release.matches(folder / release.filename))
        self.assertTrue((self.channel / "v0.5.6" / "MostradorLocal-0.5.6-windows-x64.exe").exists())
        stage_channel(folder, self.channel, release, manifest, self.key, "Notas distintas")
        self.assertEqual(index.read_bytes(), signed)

    def test_wrong_key_and_downgrade_leave_channel_alone(self):
        index = self.channel / INDEX_NAME
        before = index.read_bytes()
        folder = self.package("0.5.7")
        release, manifest = read_package(folder, "v0.5.7", "a" * 40)
        with self.assertRaisesRegex(UpdateError, "firma"):
            stage_channel(folder, self.channel, release, manifest, Ed25519PrivateKey.generate(), "")
        folder = self.package("0.5.5")
        release, manifest = read_package(folder, "v0.5.5", "a" * 40)
        with self.assertRaisesRegex(UpdateError, "versión superior"):
            stage_channel(folder, self.channel, release, manifest, self.key, "")
        self.assertEqual(index.read_bytes(), before)

    def test_initial_publish_in_new_subdirectory_preserves_legacy_index(self):
        legacy = (self.channel / INDEX_NAME).read_bytes()
        folder = self.package("0.5.8")
        release, manifest = read_package(folder, "v0.5.8", "a" * 40)
        production = self.channel / "estable"
        key = Ed25519PrivateKey.generate()
        stage_channel(folder, production, release, manifest, key, "Primer lanzamiento del canal")
        signed = (production / INDEX_NAME).read_bytes()
        installed = verify_signed_index(signed, key.public_key())
        self.assertTrue(installed.matches(production / "v0.5.8" / installed.filename))
        self.assertEqual((self.channel / INDEX_NAME).read_bytes(), legacy)

    def test_package_rejects_unexpected_commit_and_changed_binary(self):
        folder = self.package("0.5.7")
        with self.assertRaises(UpdateError):
            read_package(folder, "v0.5.7", "b" * 40)
        (folder / "Mostral-0.5.7-windows-x64.exe").write_bytes(b"modified installer")
        with self.assertRaises(UpdateError):
            read_package(folder, "v0.5.7", "a" * 40)
