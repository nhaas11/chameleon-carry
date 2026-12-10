import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["CHAMELEON_CARRY_NO_DESKTOP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chameleon_carry as carry  # noqa: E402

ZYPPER_TABLE = """S  | Repository            | Name             | Version | Arch
---+-----------------------+------------------+---------+-------
i+ | Main Repository (OSS) | filezilla        | 3.69-1  | x86_64
i+ | Main Repository (OSS) | kernel-default   | 6.18-1  | x86_64
i+ | Packman               | vlc-codecs       | 3.0-1   | x86_64
i+ | Main Repository (OSS) | gh               | 2.8-1   | x86_64
i+ | Main Repository (OSS) | kernel-firmware-intel | 1-1 | noarch
i  | Main Repository (OSS) | gh               | 2.7-1   | x86_64
"""

TW = {"ID": "opensuse-tumbleweed", "VERSION_ID": "20261206", "PRETTY_NAME": "openSUSE Tumbleweed"}
SOFTWARE = {
    "os": TW,
    "packages": [{"name": "filezilla", "repo": "Main Repository (OSS)", "title": "FileZilla"},
                 {"name": "gh", "repo": "Main Repository (OSS)"},
                 {"name": "vlc-codecs", "repo": "Packman", "title": "VLC codecs"},
                 {"name": "steam", "repo": "Main Repository (NON-OSS)", "title": "Steam"},
                 {"name": "gone", "repo": "Main Repository (OSS)", "title": "Gone"},
                 {"name": "evil; rm -rf ~", "repo": "x", "title": "Evil"}],
    "repos": [{"name": "Main Repository (OSS)", "url": "http://download.opensuse.org/tumbleweed/repo/oss/"},
              {"name": "Packman", "url": "https://ftp.gwdg.de/pub/linux/misc/packman/suse/openSUSE_Tumbleweed/"}],
    "flatpaks": [{"id": "com.obsproject.Studio", "name": "OBS Studio", "origin": "flathub", "installation": "system"},
                 {"id": "org.example.Here", "name": "Here", "origin": "flathub", "installation": "system"},
                 {"id": "org.example.Mine", "name": "Mine", "origin": "flathub", "installation": "user"},
                 {"id": "org.example.Odd", "name": "Odd", "origin": "oddremote", "installation": "system"}],
    "remotes": [{"name": "flathub", "url": "https://dl.flathub.org/repo/", "installation": "system"},
                {"name": "flathub", "url": "https://dl.flathub.org/repo/", "installation": "user"},
                {"name": "oddremote", "url": "https://example.org/repo/", "installation": "system"}],
}


def fake_run(args, timeout=120):
    if args[:2] == ["flatpak", "list"]:
        return "org.example.Here\n"
    if args[:2] == ["flatpak", "remotes"]:
        return "flathub\tsystem\n"
    return ""


class SoftwareTests(unittest.TestCase):
    def test_parse_user_packages(self):
        packages = carry.parse_user_packages(ZYPPER_TABLE)
        self.assertEqual([p["name"] for p in packages], ["filezilla", "gh", "vlc-codecs"])
        self.assertEqual(packages[2]["repo"], "Packman")

    def test_same_system(self):
        self.assertTrue(carry.same_system(TW, dict(TW, VERSION_ID="20270101")))
        leap = {"ID": "opensuse-leap", "VERSION_ID": "16.0"}
        self.assertTrue(carry.same_system(leap, dict(leap)))
        self.assertFalse(carry.same_system(leap, dict(leap, VERSION_ID="16.1")))
        self.assertFalse(carry.same_system(TW, leap))

    def test_urls(self):
        self.assertEqual(carry.normal_url("https://cdn.opensuse.org/tumbleweed/repo/oss/"),
                         carry.normal_url("http://download.opensuse.org/tumbleweed/repo/oss"))
        self.assertIsNone(carry.URL_RE.match("https://x.org/a b"))
        self.assertIsNone(carry.URL_RE.match("https://x.org/$(reboot)'"))

    def plan(self):
        here_repos = [{"alias": "oss", "name": "OSS", "url": "https://cdn.opensuse.org/tumbleweed/repo/oss/",
                       "enabled": True}]
        with mock.patch.object(carry, "zypper_repos", return_value=here_repos), \
                mock.patch.object(carry, "os_release", return_value=TW), \
                mock.patch.object(carry, "package_status",
                                  return_value={"filezilla": "installed", "gh": "available", "steam": "available"}), \
                mock.patch.object(carry, "run_out", side_effect=fake_run), \
                mock.patch.object(carry.shutil, "which", return_value="/usr/bin/flatpak"):
            return carry.plan_reinstall(SOFTWARE)

    def test_plan(self):
        choices, notes = self.plan()
        by = {c.name: c for c in choices}
        self.assertNotIn("filezilla", by)                       # already installed
        self.assertNotIn("evil; rm -rf ~", by)                  # rejected name
        self.assertEqual((by["gh"].kind, by["gh"].checked, by["gh"].enabled), ("package", False, True))
        self.assertEqual((by["steam"].kind, by["steam"].checked), ("app", True))
        self.assertEqual(by["vlc-codecs"].repo[0], "Packman")   # repo added first
        self.assertFalse(by["gone"].enabled)                    # its repo is here, the package isn't
        self.assertNotIn("org.example.Here", by)
        self.assertTrue(by["com.obsproject.Studio"].enabled and not by["com.obsproject.Studio"].add_flathub)
        self.assertTrue(by["org.example.Mine"].add_flathub)     # user Flathub isn't set up here
        self.assertFalse(by["org.example.Odd"].enabled)
        self.assertTrue(any("already installed" in n for n in notes))

    def test_script(self):
        choices, _ = self.plan()
        for c in choices:
            c.checked = c.enabled
        script = carry.reinstall_script(choices)
        self.assertIn("sudo zypper addrepo --refresh --name Packman "
                      "https://ftp.gwdg.de/pub/linux/misc/packman/suse/openSUSE_Tumbleweed/ carry-packman", script)
        self.assertIn("sudo zypper refresh", script)
        self.assertIn("sudo zypper install gh vlc-codecs steam", script)
        self.assertIn("flatpak install --system flathub com.obsproject.Studio", script)
        self.assertIn("flatpak remote-add --if-not-exists --user flathub "
                      "https://dl.flathub.org/repo/flathub.flatpakrepo", script)
        self.assertIn("flatpak install --user flathub org.example.Mine", script)
        self.assertNotIn("Odd", script)
        self.assertNotIn("gone", script)

    def test_script_logs_results(self):
        script = carry.reinstall_script([carry.AppChoice("app", "gimp", "GIMP")], Path("/tmp/my logs/carry.log"))
        self.assertIn("LOG='/tmp/my logs/carry.log'", script)
        self.assertIn("status=$?", script)
        self.assertIn("\"$status\" 'sudo zypper install gimp' >> \"$LOG\"", script)

    def test_script_quotes_and_rejects(self):
        bad = [carry.AppChoice("app", "ok-pkg", "OK", repo=("My Repo's (x)", "https://example.org/r/")),
               carry.AppChoice("app", "bad;reboot", "Bad"),
               carry.AppChoice("app", "x", "X", repo=("Evil", "https://example.org/$(reboot)"))]
        script = carry.reinstall_script(bad)
        self.assertIn("--name 'My Repo'\"'\"'s (x)'", script)
        self.assertNotIn("bad;reboot", script)
        self.assertNotIn("$(reboot)", script)

    def test_backup_holds_the_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, path = Path(tmp) / "home", Path(tmp) / "b.tar.gz"
            base.mkdir()
            with mock.patch.object(carry, "gather_software", return_value=SOFTWARE):
                manifest = carry.create_backup(["software"], path, base=base)
            self.assertEqual(manifest["categories"], ["software"])
            self.assertEqual(carry.read_software(path)["packages"][0]["name"], "filezilla")
            with tarfile.open(path) as tar:
                self.assertEqual(sorted(tar.getnames()), ["extra/software.json", "manifest.json"])


if __name__ == "__main__":
    unittest.main()
