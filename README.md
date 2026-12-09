# Chameleon Carry

Part of [Chameleon Tweaks](https://github.com/nhaas11/chameleon-tweaks): everyday system settings for openSUSE.

Bring your KDE Plasma desktop to a fresh install or another PC: panels, widgets, themes, shortcuts and
app settings, in one backup file.

Plasma's own "save as Global Theme" keeps your look. Chameleon Carry also brings your widgets' settings,
shortcuts, window rules, menu favorites and app settings, and it does what copying config files by hand
gets wrong:

- **Wallpapers come along.** Wallpapers you picked from your own folders go into the backup, and the
  restore points the desktop at them, even when your username is different on the new PC.
- **No secrets or machine-specific files.** Backups never contain passwords (KWallet), KDE Connect keys,
  recent-files history or monitor layouts. Menu favorites are taken from the activity database without
  its history.
- **Undo.** Before a restore, your current settings are saved; **Undo Last Restore** puts them back and
  removes files the restore added.
- **Safe restore.** Plasma rewrites some of its files while it runs, so the desktop is stopped for a few
  seconds while files are replaced, then started again. A backup can only write to the settings files
  and folders listed below, never anywhere else in your home folder.
- **Missing pieces are listed.** Widgets and themes installed as system packages aren't copied; after a
  restore you get a list of any that this PC doesn't have.

## What it carries

| Part | Files (in your home folder) |
|---|---|
| Panels and widgets | `plasma-org.kde.plasma.desktop-appletsrc`, `plasmashellrc`, activities, menu favorites, `~/.local/share/plasma/plasmoids` |
| Appearance | `kdeglobals`, `plasmarc`, `kscreenlockerrc`, `ksplashrc`, GTK settings, `~/.local/share/{icons,color-schemes,aurorae,wallpapers}`, downloaded Plasma styles and global themes |
| Fonts you installed | `~/.local/share/fonts` |
| Windows and desktops | `kwinrc`, `kwinrulesrc`, `~/.local/share/kwin` |
| Shortcuts | `kglobalshortcutsrc`, your command shortcuts (`net.local.*.desktop`) |
| App settings | Dolphin and its Places, Konsole profiles, Kate, Okular, Gwenview, Spectacle, Ark |
| Keyboard, mouse and region | `kxkbrc`, `kcminputrc`, `plasma-localerc` |

You choose which parts to back up, and again which parts to restore.

## Use it

1. On the old PC: open Chameleon Carry, **Back Up › Save Backup…**. Copy the file to the other PC, for
   example on a USB drive.
2. On the new PC: **Restore › Open Backup…**, choose the parts, **Restore…**, then log out and back in.

Restoring a backup from a newer Plasma version onto an older one warns first. If a panel was on a
monitor the new PC doesn't have, Plasma moves or drops it.

## Install

With Chameleon Tweaks: open it and click Install next to Chameleon Carry. Or:

```
sudo zypper install chameleon-carry
```

(after adding the Chameleon Tweaks repository; see its README).

## Run from source

Needs python3-qt6. `python3 chameleon_carry.py`; tests: `python3 -m unittest discover -s tests`.

Not an official openSUSE or KDE product. MIT License.
