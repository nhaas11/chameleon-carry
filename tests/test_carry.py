import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

os.environ["CHAMELEON_CARRY_NO_DESKTOP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chameleon_carry as carry  # noqa: E402

APPLETS = """[Containments][1]
plugin=org.kde.plasma.folder

[Containments][1][Wallpaper][org.kde.image][General]
Image=file://{home}/Downloads/My Wallpaper.png

[Containments][2]
plugin=org.kde.panel
"""


def make_db(path: Path, links):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE ResourceLink (usedActivity TEXT, initiatingAgent TEXT, targettedResource TEXT, "
               "PRIMARY KEY(usedActivity, initiatingAgent, targettedResource))")
    db.execute("CREATE TABLE ResourceEvent (usedActivity TEXT, initiatingAgent TEXT, targettedResource TEXT, "
               "start INTEGER, end INTEGER)")
    db.executemany("INSERT INTO ResourceLink VALUES (?, ?, ?)", links)
    db.execute("INSERT INTO ResourceEvent VALUES (':global', 'org.kde.dolphin', 'file:///secret.pdf', 1, 2)")
    db.commit()
    db.close()


def write(base: Path, rel: str, text: str = "x") -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class CarryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old = root / "home" / "olduser"
        self.new = root / "home" / "newuser"
        self.old.mkdir(parents=True)
        self.new.mkdir(parents=True)
        o = self.old
        write(o, ".config/plasma-org.kde.plasma.desktop-appletsrc", APPLETS.format(home=o))
        write(o, "Downloads/My Wallpaper.png", "PNG")
        write(o, ".config/kdeglobals", "[Icons]\nTheme=MyIcons\n")
        write(o, ".local/share/icons/MyIcons/index.theme", "[Icon Theme]\n")
        os.symlink("index.theme", o / ".local/share/icons/MyIcons/link.theme")
        write(o, ".local/share/icons/MyIcons/icon-theme.cache", "cache")
        write(o, ".config/kwinrc", "[Desktops]\nNumber=4\n")
        write(o, ".local/share/user-places.xbel", f'<bookmark href="file://{o}/Projects"/>')
        write(o, ".local/share/applications/net.local.mycmd.desktop", f"Exec={o}/bin/thing\n")
        write(o, ".local/share/applications/other.desktop", "not a shortcut")
        write(o, ".local/share/kdeconnect/privateKey.pem", "SECRET")
        write(o, ".config/kwalletrc", "wallet")
        make_db(o / carry.ACTIVITY_DB, [(":global", "org.kde.plasma.favorites.applications", "applications:a.desktop"),
                                        (":global", "org.kde.other", "applications:b.desktop")])
        make_db(self.new / carry.ACTIVITY_DB, [(":global", "org.kde.plasma.favorites.applications",
                                                "applications:old.desktop")])
        self.backup = root / "backup.tar.gz"

    def tearDown(self):
        self.tmp.cleanup()

    def names(self):
        with tarfile.open(self.backup) as tar:
            return tar.getnames()

    def test_collect_and_categories(self):
        rels = carry.collect(list(carry.FILE_KEYS), self.old)
        self.assertIn(".local/share/icons/MyIcons/link.theme", rels)
        self.assertIn(".local/share/applications/net.local.mycmd.desktop", rels)
        self.assertNotIn(".local/share/applications/other.desktop", rels)
        self.assertNotIn(".local/share/icons/MyIcons/icon-theme.cache", rels)
        self.assertFalse(any("kdeconnect" in r or "kwallet" in r for r in rels))
        self.assertEqual(carry.category_of(".bashrc"), None)
        self.assertEqual(carry.category_of(".config/autostart/evil.desktop"), None)

    def test_backup_contents(self):
        manifest = carry.create_backup(["panels", "appearance", "shortcuts"], self.backup, base=self.old)
        names = self.names()
        self.assertIn("manifest.json", names)
        self.assertIn("wallpapers/1/My Wallpaper.png", names)
        self.assertIn(carry.LINKS_MEMBER, names)
        self.assertNotIn("home/.config/kwinrc", names)           # windows not chosen
        self.assertFalse(any(carry.ACTIVITY_DB in n for n in names))   # history database never included
        self.assertEqual(manifest["home"], str(self.old))
        with tarfile.open(self.backup) as tar:
            links = json.loads(tar.extractfile(carry.LINKS_MEMBER).read())
        self.assertEqual(links, [[":global", "org.kde.plasma.favorites.applications", "applications:a.desktop"]])

    def test_restore_to_new_user_and_undo(self):
        carry.create_backup(list(carry.FILE_KEYS), self.backup, base=self.old)
        write(self.new, ".config/kwinrc", "[Desktops]\nNumber=1\n")
        result = carry.restore_backup(self.backup, ["panels", "appearance", "windows", "shortcuts", "apps"],
                                      base=self.new, log=lambda _m: None)
        n = self.new
        applets = (n / ".config/plasma-org.kde.plasma.desktop-appletsrc").read_text()
        moved = n / ".local/share/wallpapers/Chameleon Carry/My Wallpaper.png"
        self.assertTrue(moved.is_file())
        self.assertIn(f"Image=file://{moved}", applets)
        self.assertNotIn("olduser", applets)
        self.assertIn(f"file://{n}/Projects", (n / ".local/share/user-places.xbel").read_text())
        self.assertIn(f"Exec={n}/bin/thing", (n / ".local/share/applications/net.local.mycmd.desktop").read_text())
        self.assertEqual(os.readlink(n / ".local/share/icons/MyIcons/link.theme"), "index.theme")
        self.assertIn("Number=4", (n / ".config/kwinrc").read_text())
        self.assertEqual(carry.read_favorites(n), [[":global", "org.kde.plasma.favorites.applications",
                                                     "applications:a.desktop"]])
        self.assertEqual(result["problems"], [])
        self.assertNotIn("Icon theme: MyIcons", result["missing"])     # it came along
        self.assertTrue(carry.undo_file(n).is_file())

        # Undo: old values back, files the restore added are gone
        carry.restore_backup(carry.undo_file(n), carry.read_manifest(carry.undo_file(n))["categories"],
                             make_undo=False, base=n, log=lambda _m: None)
        self.assertIn("Number=1", (n / ".config/kwinrc").read_text())
        self.assertFalse((n / ".config/plasma-org.kde.plasma.desktop-appletsrc").exists())
        self.assertFalse((n / ".local/share/icons/MyIcons/index.theme").exists())
        self.assertEqual(carry.read_favorites(n), [[":global", "org.kde.plasma.favorites.applications",
                                                     "applications:old.desktop"]])

    def test_log(self):
        carry.create_backup(list(carry.FILE_KEYS), self.backup, base=self.old)
        old_log = carry.log_file(self.old).read_text()
        self.assertIn("Backup saved", old_log)
        self.assertIn(f"File: {self.backup}", old_log)
        self.assertIn("Wallpaper: " + str(self.old / "Downloads/My Wallpaper.png"), old_log)
        carry.restore_backup(self.backup, ["panels", "appearance"], base=self.new, log=lambda _m: None)
        carry.restore_backup(carry.undo_file(self.new), ["panels", "appearance"], make_undo=False, base=self.new,
                             log=lambda _m: None)
        log = carry.log_file(self.new).read_text()
        self.assertIn("  Restore\n", log)
        self.assertIn("~/.config/plasma-org.kde.plasma.desktop-appletsrc", log)
        self.assertIn("~/.local/share/icons/ (2 files)", log)
        self.assertIn("Settings before the restore saved for Undo", log)
        self.assertIn("Menu favorites: 1", log)
        self.assertIn("Undo of the last restore", log)
        self.assertIn("Removed (added by the restore being undone): ~/.config/plasma-org.kde.plasma.desktop-appletsrc",
                      log)
        self.assertNotIn("Backup saved", log)                  # the Undo copy isn't logged as a backup
        broken = self.backup.with_name("broken.tar.gz")
        broken.write_bytes(b"junk")
        with self.assertRaises(carry.BackupError):
            carry.restore_backup(broken, ["panels"], base=self.new, log=lambda _m: None)
        self.assertIn("Restore FAILED", carry.log_file(self.new).read_text())

    def test_only_chosen_parts(self):
        carry.create_backup(["windows", "apps"], self.backup, base=self.old)
        carry.restore_backup(self.backup, ["apps"], base=self.new, log=lambda _m: None)
        self.assertFalse((self.new / ".config/kwinrc").exists())
        self.assertTrue((self.new / ".local/share/user-places.xbel").exists())

    def test_tampered_backup_cannot_write_elsewhere(self):
        manifest = {"format": 1, "app": carry.APP_NAME, "categories": ["appearance"], "home": "/home/x"}
        with tarfile.open(self.backup, "w:gz") as tar:
            for name, data in (("manifest.json", json.dumps(manifest).encode()),
                               ("home/.bashrc", b"evil"), ("home/.config/autostart/evil.desktop", b"evil"),
                               ("home/../outside", b"evil"), ("home/.config/kdeglobals", b"[General]\n")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("home/.local/share/icons/x/escape")
            link.type, link.linkname = tarfile.SYMTYPE, "../../../../.ssh/id_rsa"
            tar.addfile(link)
        result = carry.restore_backup(self.backup, ["appearance"], base=self.new, log=lambda _m: None)
        self.assertTrue((self.new / ".config/kdeglobals").is_file())
        self.assertFalse((self.new / ".bashrc").exists())
        self.assertFalse((self.new / ".config/autostart").exists())
        self.assertFalse((self.new.parent / "outside").exists())
        self.assertFalse((self.new / ".local/share/icons/x/escape").is_symlink())
        self.assertTrue(any("link" in p for p in result["problems"]))

    def test_not_a_backup(self):
        self.backup.write_bytes(b"not a tarball")
        with self.assertRaises(carry.BackupError):
            carry.read_manifest(self.backup)

    def test_rewrite_only_whole_home(self):
        text = "a=/home/olduser/x\nb=/home/olduser2/y\nc=/home/olduser\n"
        self.assertEqual(carry.rewrite_text(text, "/home/olduser", "/home/new", {}),
                         "a=/home/new/x\nb=/home/olduser2/y\nc=/home/new\n")


if __name__ == "__main__":
    unittest.main()
