"""The Unraid template and its installer (#176): the image, addresses and state folder an operator gets."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "contrib" / "salvagarr.xml"
INSTALLER = ROOT / "scripts" / "install-unraid-template.sh"
RAW = "https://raw.githubusercontent.com/BWBama85/salvagarr/main/"
IMAGE = "ghcr.io/bwbama85/salvagarr:latest"


class UnraidTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.template = ElementTree.parse(TEMPLATE).getroot()

    def test_it_names_the_renamed_image_and_repository(self) -> None:
        self.assertEqual(self.template.findtext("Name"), "salvagarr")
        self.assertTrue(self.template.findtext("Overview").startswith("Salvagarr "))
        self.assertEqual(self.template.findtext("Repository"), IMAGE)
        self.assertEqual(self.template.findtext("Project"), "https://github.com/BWBama85/salvagarr")
        self.assertEqual(self.template.findtext("Support"), "https://github.com/BWBama85/salvagarr/issues")

    def test_its_addresses_lead_to_files_of_this_repository(self) -> None:
        self.assertEqual(self.template.findtext("TemplateURL"), RAW + "contrib/salvagarr.xml")
        icon = self.template.findtext("Icon") or ""
        self.assertTrue(icon.startswith(RAW), icon)
        self.assertTrue(ElementTree.parse(ROOT / icon.removeprefix(RAW)).getroot().tag.endswith("}svg"), icon)

    def test_an_earlier_install_finds_its_state_by_default(self) -> None:
        # The names are those from before the rename: with others, the new container would start empty.
        entries = {entry.get("Target"): entry for entry in self.template.iter("Config")}
        for target, path in {
            "/config": "/mnt/user/appdata/unraid-cache-cleaner",
            "STATE_DB_PATH": "/config/state.sqlite3",
            "REPORT_PATH": "/config/last-run.json",
            "PLEX_DUPLICATE_REPORT_PATH": "/config/plex-duplicates.json",
            "HASH_CACHE_PATH": "/config/hash-cache.sqlite3",
        }.items():
            self.assertEqual((entries[target].get("Default"), entries[target].text), (path, path), target)


class InstallerTests(unittest.TestCase):
    def test_it_installs_this_template_under_its_new_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Unraid's flash drive, and a curl that notes the address and answers with the template.
            flash = Path(tmp, "boot", "config")
            flash.mkdir(parents=True)
            curl = Path(tmp, "bin", "curl")
            curl.parent.mkdir()
            curl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ASKED"\ncat "$TEMPLATE"\n', encoding="utf-8")
            curl.chmod(0o755)
            script = Path(tmp, "install.sh")
            script.write_text(INSTALLER.read_text(encoding="utf-8").replace("/boot/config", "$FLASH"), encoding="utf-8")
            asked = Path(tmp, "asked")
            env = {"PATH": f"{curl.parent}{os.pathsep}{os.environ['PATH']}", "TMPDIR": tmp,
                   "FLASH": str(flash), "ASKED": str(asked), "TEMPLATE": str(TEMPLATE)}

            done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)

            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(asked.read_text(encoding="utf-8").splitlines()[-1], RAW + "contrib/salvagarr.xml")
            installed = flash / "plugins" / "dockerMan" / "templates-user"
            self.assertEqual([path.name for path in installed.iterdir()], ["salvagarr.xml"])
            self.assertEqual((installed / "salvagarr.xml").read_bytes(), TEMPLATE.read_bytes())
            earlier, new = done.stdout.split("For a new install, in Unraid:\n")
            self.assertIn("already runs unraid-cache-cleaner, the project's old name, do not\nadd a second", earlier)
            self.assertIn("change its Repository to the image below", earlier)
            self.assertIn("https://github.com/BWBama85/salvagarr#move-an-installed-container\n", earlier)
            self.assertIn("Select the 'salvagarr' template.", new)
            self.assertIn(f"Published image:\n  {IMAGE}\n", new)
            self.assertIn("\n### Move an installed container\n", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_the_documents_give_the_command_that_runs_it(self) -> None:
        command = f"curl -fsSL {RAW}scripts/{INSTALLER.name} | bash\n"
        for name in ("README.md", "docs/unraid.md"):
            self.assertIn(command, (ROOT / name).read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
