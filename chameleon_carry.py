#!/usr/bin/env python3
"""Chameleon Carry: back up your KDE Plasma desktop and bring it to a fresh install or another PC.

A backup is one .tar.gz file with your panels and widgets, appearance, window settings, shortcuts and app
settings. It never contains passwords (KWallet), KDE Connect keys, recent-files history or monitor layouts.
Restoring saves the current settings first, so a restore can be undone.
"""
import json
import os
import shlex
import posixpath
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote
from xml.etree import ElementTree

APP_NAME = "Chameleon Carry"
VERSION = "0.2"
FORMAT = 1


def home() -> Path:
    return Path.home()


@dataclass(frozen=True)
class Category:
    key: str
    title: str
    description: str
    paths: tuple[str, ...]      # relative to the home folder; a trailing "/" means a whole folder


CATEGORIES = (
    Category("panels", "Panels and widgets",
             "Panels and widgets with their settings, desktop wallpaper, menu favorites, downloaded widgets.",
             (".config/plasma-org.kde.plasma.desktop-appletsrc", ".config/plasmashellrc",
              ".config/kactivitymanagerdrc", ".config/kactivitymanagerd-statsrc", ".config/plasmanotifyrc",
              ".local/share/plasma/plasmoids/")),
    Category("appearance", "Appearance",
             "Global theme, colors, Plasma style, icons, cursors, fonts, window borders, lock screen, GTK style.",
             (".config/kdeglobals", ".config/plasmarc", ".config/ksplashrc", ".config/kscreenlockerrc",
              ".config/breezerc", ".config/kdedefaults/", ".config/gtk-3.0/settings.ini",
              ".config/gtk-4.0/settings.ini", ".config/gtkrc", ".config/gtkrc-2.0", ".config/Trolltech.conf",
              ".config/fontconfig/", ".local/share/plasma/desktoptheme/", ".local/share/plasma/look-and-feel/",
              ".local/share/plasma/layout-templates/", ".local/share/color-schemes/", ".local/share/icons/",
              ".local/share/aurorae/", ".local/share/wallpapers/")),
    Category("fonts", "Fonts you installed",
             "Fonts you added yourself (in your home folder). Font files can be large.",
             (".local/share/fonts/",)),
    Category("windows", "Windows and desktops",
             "Window behavior, effects, window rules, virtual desktops, task switcher, and KWin scripts.",
             (".config/kwinrc", ".config/kwinrulesrc", ".local/share/kwin/")),
    Category("shortcuts", "Shortcuts",
             "Keyboard shortcuts, including your own command shortcuts.",
             (".config/kglobalshortcutsrc", ".config/khotkeysrc", ".local/share/applications/net.local.")),
    Category("apps", "App settings",
             "Dolphin (with its Places), Konsole profiles, Kate, Okular, Gwenview, Spectacle and Ark.",
             (".config/dolphinrc", ".local/share/dolphin/", ".local/share/user-places.xbel", ".config/konsolerc",
              ".local/share/konsole/", ".config/katerc", ".config/kwriterc", ".config/okularrc",
              ".config/okularpartrc", ".config/gwenviewrc", ".config/spectaclerc", ".config/arkrc",
              ".local/share/kxmlgui5/")),
    Category("input", "Keyboard, mouse and region",
             "Keyboard layouts, mouse and touchpad settings, language and formats.",
             (".config/kxkbrc", ".config/kcminputrc", ".config/plasma-localerc", ".config/ktimezonedrc")),
)
# Not files: a list of the apps you installed, to reinstall them on the new PC
SOFTWARE = Category("software", "Your installed apps",
                    "A list of the apps you installed yourself (openSUSE packages and Flatpaks), to reinstall them.",
                    ())
CATEGORIES = CATEGORIES + (SOFTWARE,)
BY_KEY = {c.key: c for c in CATEGORIES}
FILE_KEYS = tuple(c.key for c in CATEGORIES if c.paths)

# Never in a backup, even inside a folder that is: caches, locks, secrets
SKIP_NAMES = {"icon-theme.cache", ".directory.lock"}
SKIP_PARTS = ("kwalletd", "kdeconnect", "__pycache__")
# Files whose text may name the old home folder or wallpapers: rewritten on restore
REWRITE_SUFFIXES = (".desktop", ".xbel", ".ini", ".conf", ".profile", ".colorscheme", ".json")
REWRITE_LIMIT = 4 * 1024 * 1024
# Config files that point at wallpapers, and the category that brings them
WALLPAPER_SOURCES = {".config/plasma-org.kde.plasma.desktop-appletsrc": "panels",
                     ".config/kscreenlockerrc": "appearance"}
FAVORITES_AGENT = "org.kde.plasma.favorites"
ACTIVITY_DB = ".local/share/kactivitymanagerd/resources/database"
LINKS_MEMBER = "extra/favorites.json"
SOFTWARE_MEMBER = "extra/software.json"


# ----- what belongs where -----
def category_of(rel: str) -> str | None:
    for category in CATEGORIES:
        for path in category.paths:
            if rel == path or (path.endswith("/") and rel.startswith(path)) \
                    or (path.endswith(".") and rel.startswith(path) and "/" not in rel[len(path):]):
                return category.key
    return None


def skipped(rel: str) -> bool:
    name = posixpath.basename(rel)
    return name in SKIP_NAMES or name.endswith((".lock", ".tmp", "~")) or any(p in rel.split("/") for p in SKIP_PARTS)


def collect(keys: list[str], base: Path | None = None) -> list[str]:
    """The files (relative paths) of these categories that exist, folders walked, symlinks kept as links."""
    base = base or home()
    found = []
    for key in keys:
        for path in BY_KEY[key].paths:
            if path.endswith("."):                      # a file name prefix, such as net.local.*.desktop
                folder = base / posixpath.dirname(path)
                prefix = posixpath.basename(path)
                if folder.is_dir():
                    found += [posixpath.join(posixpath.dirname(path), p.name) for p in sorted(folder.iterdir())
                              if p.name.startswith(prefix) and (p.is_file() or p.is_symlink())]
                continue
            target = base / path
            if path.endswith("/"):
                if not target.is_dir() or target.is_symlink():
                    continue
                for root, dirs, files in os.walk(target):
                    dirs.sort()
                    for name in sorted(files) + [d for d in dirs if (Path(root) / d).is_symlink()]:
                        full = Path(root) / name
                        if full.is_file() or full.is_symlink():
                            found.append(full.relative_to(base).as_posix())
                    dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            elif target.is_file() or target.is_symlink():
                found.append(path)
    return [rel for rel in dict.fromkeys(found) if not skipped(rel)]


def size_of(rels: list[str], base: Path | None = None) -> int:
    base = base or home()
    total = 0
    for rel in rels:
        try:
            total += (base / rel).lstat().st_size
        except OSError:
            pass
    return total


def human_size(size: int) -> str:
    for unit, scale in (("GB", 10 ** 9), ("MB", 10 ** 6), ("KB", 10 ** 3)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} bytes"


# ----- the log -----
LOG_LIMIT = 1_000_000


def log_file(base: Path | None = None) -> Path:
    """~/.local/state/chameleon-carry/carry.log (the standard place for app logs)."""
    state = os.environ.get("XDG_STATE_HOME") if base is None else None
    return Path(state or (base or home()) / ".local/state") / "chameleon-carry" / "carry.log"


def write_log(title: str, lines=(), base: Path | None = None) -> None:
    path = log_file(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            os.replace(path, path.with_name("carry.log.1"))     # keep one older log
        with path.open("a", encoding="utf-8") as log:
            log.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')}  {title}\n")
            for line in lines:
                log.write(f"    {line}\n")
            log.write("\n")
    except OSError:
        pass


def summarize_files(rels: list[str]) -> list[str]:
    """Settings files one per line; files inside folders (themes, fonts) counted per folder."""
    folders: dict[str, int] = {}
    singles = []
    for rel in rels:
        key = category_of(rel)
        folder = next((p for p in BY_KEY[key].paths if p.endswith("/") and rel.startswith(p)), None) if key else None
        if folder:
            folders[folder] = folders.get(folder, 0) + 1
        else:
            singles.append(rel)
    return [f"~/{r}" for r in singles] + [f"~/{f} ({n} file{'s' if n != 1 else ''})" for f, n in folders.items()]


def part_names(keys) -> str:
    return ", ".join(BY_KEY[k].title for k in keys if k in BY_KEY)


# ----- KDE config files -----
def read_kconfig(path: Path) -> dict[str, dict[str, str]]:
    """Groups ("[Containments][1][General]" -> "Containments][1][General") and their keys; enough to look things up."""
    groups: dict[str, dict[str, str]] = {}
    current = groups.setdefault("", {})
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return groups
    for line in lines:
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = groups.setdefault(line[1:-1], {})
        elif "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            current[re.sub(r"\[\$[a-z]+\]$", "", key.strip())] = value.strip()
    return groups


def wallpaper_path(value: str) -> str | None:
    """A wallpaper setting (file:// URL or path) as a local path."""
    value = value.strip()
    if value.startswith("file://"):
        value = unquote(value[7:])
    return value if value.startswith("/") else None


def wallpapers_in(path: Path) -> list[str]:
    found = []
    for group, keys in read_kconfig(path).items():
        if "Wallpaper" in group or "Greeter" in group:
            image = wallpaper_path(keys.get("Image", ""))
            if image:
                found.append(image)
    return list(dict.fromkeys(found))


def plasma_version() -> str:
    """From the package database; plasmashell --version needs a running desktop."""
    for args in (["rpm", "-q", "--qf", "%{VERSION}", "plasma6-workspace"], ["plasmashell", "--version"]):
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = re.search(r"(\d+\.\d+(?:\.\d+)?)", out.stdout) if out.returncode == 0 else None
        if match:
            return match.group(1)
    return ""


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version)[:2])


# ----- menu favorites (links only: the database's history never leaves the PC) -----
def read_favorites(base: Path | None = None) -> list[list[str]]:
    db = (base or home()) / ACTIVITY_DB
    if not db.is_file():
        return []
    try:
        source = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = source.execute("SELECT usedActivity, initiatingAgent, targettedResource FROM ResourceLink "
                                  "WHERE initiatingAgent LIKE ?", (FAVORITES_AGENT + "%",)).fetchall()
        finally:
            source.close()
    except sqlite3.Error:
        return []
    return [list(r) for r in rows]


def write_favorites(rows: list[list[str]], base: Path | None = None) -> bool:
    """Replace the menu favorites in the activity database (kactivitymanagerd must be stopped)."""
    db = (base or home()) / ACTIVITY_DB
    if not db.is_file():
        return False
    try:
        target = sqlite3.connect(db, timeout=10)
        try:
            with target:
                target.execute("DELETE FROM ResourceLink WHERE initiatingAgent LIKE ?", (FAVORITES_AGENT + "%",))
                target.executemany("INSERT OR IGNORE INTO ResourceLink (usedActivity, initiatingAgent, "
                                   "targettedResource) VALUES (?, ?, ?)", [tuple(r[:3]) for r in rows])
        finally:
            target.close()
    except sqlite3.Error:
        return False
    return True


# ----- backing up -----
def default_backup_name() -> str:
    host = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname().split(".")[0]) or "desktop"
    return f"Chameleon-Carry-{host}-{time.strftime('%Y-%m-%d')}.tar.gz"


def create_backup(keys: list[str], destination: Path, extra: dict | None = None, wallpapers: bool = True,
                  base: Path | None = None) -> dict:
    """Write a backup of these categories; returns its manifest."""
    base = base or home()
    rels = collect(keys, base)
    software: dict = {}
    manifest = {
        "format": FORMAT, "app": APP_NAME, "version": VERSION, "created": time.strftime("%Y-%m-%d %H:%M"),
        "host": socket.gethostname().split(".")[0], "home": str(base), "plasma": plasma_version(),
        "categories": keys, "files": len(rels), "wallpapers": [],
    }
    manifest.update(extra or {})
    included_dirs = [p for k in keys for p in BY_KEY[k].paths if p.endswith("/")]
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    with tarfile.open(partial, "w:gz") as tar:
        for rel in rels:
            tar.add(base / rel, arcname="home/" + rel, recursive=False)
        if wallpapers:
            number = 0
            for source, key in WALLPAPER_SOURCES.items():
                if key not in keys:
                    continue
                for image in wallpapers_in(base / source):
                    path = Path(image)
                    # System wallpapers exist on the new PC too; ones in an included folder are already in
                    if image.startswith("/usr/") or not path.is_file() or any(
                            image.startswith(str(base / d)) for d in included_dirs):
                        continue
                    number += 1
                    member = f"wallpapers/{number}/{path.name}"
                    tar.add(path, arcname=member)
                    manifest["wallpapers"].append({"original": image, "member": member, "category": key})
        if SOFTWARE.key in keys:
            software = gather_software()
            data = json.dumps(software, indent=1).encode()
            info = tarfile.TarInfo(SOFTWARE_MEMBER)
            info.size, info.mtime = len(data), int(time.time())
            tar.addfile(info, _bytes_io(data))
        if "panels" in keys:
            data = json.dumps(read_favorites(base)).encode()
            info = tarfile.TarInfo(LINKS_MEMBER)
            info.size, info.mtime = len(data), int(time.time())
            tar.addfile(info, _bytes_io(data))
        data = json.dumps(manifest, indent=1).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size, info.mtime = len(data), int(time.time())
        tar.addfile(info, _bytes_io(data))
    os.replace(partial, destination)
    if not manifest.get("undo"):
        lines = [f"File: {destination} ({human_size(destination.stat().st_size)})", f"Parts: {part_names(keys)}",
                 f"{len(rels)} file{'s' if len(rels) != 1 else ''}"]
        lines += [f"Wallpaper: {w['original']}" for w in manifest["wallpapers"]]
        if software:
            lines.append(f"App list: {len(software.get('packages', []))} openSUSE packages, "
                         f"{len(software.get('flatpaks', []))} Flatpak apps")
        write_log("Backup saved", lines, base)
    return manifest


def _bytes_io(data: bytes):
    import io
    return io.BytesIO(data)


# ----- your installed apps -----
# Names and addresses from a backup end up in commands: only these shapes are accepted
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,127}$")
# ($ for $releasever in Leap repository addresses; arguments are quoted anyway)
URL_RE = re.compile(r"^https?://[A-Za-z0-9._~:/?#@&=+,%$-]+$")
# Hardware-specific packages: they belong to the old PC, not to the person
HARDWARE_RE = re.compile(r"^(kernel-|ucode-|patterns-|xf86-video-|nvidia|virtualbox-guest|open-vm-tools)"
                         r"|-kmp-|firmware")
FLATHUB_URL = "https://dl.flathub.org/repo/"
FLATHUB_REPO_FILE = "https://dl.flathub.org/repo/flathub.flatpakrepo"


def run_out(args: list[str], timeout: int = 120) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def os_release() -> dict[str, str]:
    info = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            for line in Path(path).read_text().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    info[key] = value.strip().strip('"')
            break
        except OSError:
            continue
    return {k: info.get(k, "") for k in ("ID", "VERSION_ID", "PRETTY_NAME")}


def same_system(a: dict, b: dict) -> bool:
    """Repositories fit both PCs: same distribution, and for Leap the same version."""
    if not a.get("ID") or a.get("ID") != b.get("ID"):
        return False
    return a["ID"] in ("opensuse-tumbleweed", "opensuse-slowroll") or a.get("VERSION_ID") == b.get("VERSION_ID")


def zypper_repos() -> list[dict[str, str]]:
    try:
        root = ElementTree.fromstring(run_out(["zypper", "--no-refresh", "-q", "--xmlout", "repos", "--uri"]))
    except ElementTree.ParseError:
        return []
    repos = []
    for repo in root.iter("repo"):
        url = repo.findtext("url") or ""
        repos.append({"alias": repo.get("alias", ""), "name": repo.get("name", ""), "url": url.strip(),
                      "enabled": repo.get("enabled") == "1"})
    return repos


def normal_url(url: str) -> str:
    url = url.strip().lower().rstrip("/")
    url = re.sub(r"^https://", "http://", url)
    return url.replace("://cdn.opensuse.org/", "://download.opensuse.org/")


def parse_user_packages(text: str) -> list[dict[str, str]]:
    """'zypper packages --userinstalled': S | Repository | Name | Version | Arch."""
    found = {}
    for line in text.splitlines():
        cols = [c.strip() for c in line.split("|")]
        if len(cols) < 5 or not cols[0].startswith("i") or cols[2] == "Name":
            continue
        name, repo = cols[2], cols[1]
        if NAME_RE.match(name) and not HARDWARE_RE.search(name):
            found.setdefault(name, repo)
    return [{"name": n, "repo": r} for n, r in sorted(found.items())]


def desktop_titles() -> dict[str, str]:
    """Package -> the name of its app in the menu, for packages that have one."""
    titles: dict[str, str] = {}
    out = run_out(["rpm", "-qa", "--qf", "[%{=NAME}\t%{FILENAMES}\n]"])
    for line in out.splitlines():
        package, _, path = line.partition("\t")
        if not re.fullmatch(r"/usr/share/applications/[^/]+\.desktop", path) or package in titles:
            continue
        entry = read_kconfig(Path(path)).get("Desktop Entry", {})
        if entry.get("NoDisplay") == "true" or entry.get("Hidden") == "true" or not entry.get("Name"):
            continue
        titles[package] = entry["Name"]
    return titles


def parse_columns(text: str, count: int) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= count:
            rows.append([c.strip() for c in cols[:count]])
    return rows


def flatpak_installation(options: str) -> str:
    return "user" if "user" in options.split(",") else "system"


def gather_software() -> dict:
    """The apps you installed yourself: openSUSE packages (with their repositories) and Flatpak apps."""
    packages = parse_user_packages(run_out(["zypper", "--no-refresh", "-q", "packages", "--userinstalled"]))
    titles = desktop_titles()
    for package in packages:
        if package["name"] in titles:
            package["title"] = titles[package["name"]]
    repos = {r["name"]: r["url"] for r in zypper_repos() if r["name"]}
    used = sorted({p["repo"] for p in packages if p["repo"] in repos})
    flatpaks, remotes = [], []
    if shutil.which("flatpak"):
        for app_id, name, origin, installation in parse_columns(
                run_out(["flatpak", "list", "--app", "--columns=application,name,origin,installation"]), 4):
            flatpaks.append({"id": app_id, "name": name, "origin": origin, "installation": installation})
        for name, url, options in parse_columns(run_out(["flatpak", "remotes", "--columns=name,url,options"]), 3):
            remotes.append({"name": name, "url": url, "installation": flatpak_installation(options)})
    return {"os": os_release(), "packages": packages, "repos": [{"name": n, "url": repos[n]} for n in used],
            "flatpaks": flatpaks, "remotes": remotes}


@dataclass
class AppChoice:
    kind: str                   # "app" (package with a menu entry), "package" or "flatpak"
    name: str                   # package name or Flatpak ID
    title: str
    detail: str = ""
    enabled: bool = True
    checked: bool = True
    repo: tuple[str, str] | None = None     # (name, URL) of a repository to add first
    remote: str = ""
    installation: str = "system"
    add_flathub: bool = False


def package_status(names: list[str]) -> dict[str, str]:
    """name -> 'installed' or 'available' in this PC's repositories (missing names are left out).

    One search for every package is much faster than searching for each name."""
    wanted = set(names)
    status: dict[str, str] = {}
    out = run_out(["zypper", "--no-refresh", "-q", "--xmlout", "search", "-t", "package"], timeout=300)
    try:
        root = ElementTree.fromstring(out)
    except ElementTree.ParseError:
        return status
    for item in root.iter("solvable"):
        name = item.get("name", "")
        if name not in wanted:
            continue
        if item.get("status") == "installed":
            status[name] = "installed"
        else:
            status.setdefault(name, "available")
    return status


def plan_reinstall(software: dict) -> tuple[list[AppChoice], list[str]]:
    """What the backup's app list means on this PC: the apps it is missing, and whether each can be installed."""
    choices: list[AppChoice] = []
    notes: list[str] = []
    old_repos = {r.get("name"): r.get("url", "") for r in software.get("repos", [])}
    here_urls = {normal_url(r["url"]) for r in zypper_repos() if r["enabled"]}
    fits = same_system(software.get("os", {}), os_release())
    packages = [p for p in software.get("packages", []) if NAME_RE.match(str(p.get("name", "")))]
    status = package_status([p["name"] for p in packages]) if packages else {}
    installed = 0
    for package in packages:
        name, title = package["name"], str(package.get("title") or "")
        state = status.get(name)
        if state == "installed":
            installed += 1
            continue
        choice = AppChoice("app" if title else "package", name, title or name, checked=bool(title))
        if state != "available":
            repo_name = str(package.get("repo", ""))
            url = old_repos.get(repo_name, "")
            if url and URL_RE.match(url) and fits and normal_url(url) not in here_urls:
                choice.repo = (repo_name, url)
                choice.detail = f"adds the repository \u201c{repo_name}\u201d"
            else:
                choice.enabled = choice.checked = False
                choice.detail = ("not in this PC's repositories" if fits
                                 else f"from a repository for {software.get('os', {}).get('PRETTY_NAME') or 'another system'}")
        choices.append(choice)
    if installed:
        notes.append(f"{installed} of your openSUSE packages are already installed here.")

    flatpaks = [f for f in software.get("flatpaks", []) if NAME_RE.match(str(f.get("id", "")))
                and NAME_RE.match(str(f.get("origin", "")))]
    if flatpaks:
        have_flatpak = bool(shutil.which("flatpak"))
        here_apps = {row[0] for row in parse_columns(run_out(["flatpak", "list", "--app", "--columns=application"]),
                                                     1)} if have_flatpak else set()
        here_remotes = {(row[0], flatpak_installation(row[1])) for row in parse_columns(
            run_out(["flatpak", "remotes", "--columns=name,options"]), 2)} if have_flatpak else set()
        old_remotes = {(r.get("name"), r.get("installation")): r.get("url", "") for r in software.get("remotes", [])}
        already = 0
        for app in flatpaks:
            if app["id"] in here_apps:
                already += 1
                continue
            installation = "user" if app.get("installation") == "user" else "system"
            choice = AppChoice("flatpak", app["id"], str(app.get("name") or app["id"]), remote=app["origin"],
                               installation=installation)
            if not have_flatpak:
                choice.enabled = choice.checked = False
                choice.detail = "Flatpak isn't installed here (sudo zypper install flatpak)"
            elif (app["origin"], installation) not in here_remotes:
                if old_remotes.get((app["origin"], installation), "").rstrip("/") + "/" == FLATHUB_URL:
                    choice.add_flathub = True
                    choice.detail = "adds Flathub"
                else:
                    choice.enabled = choice.checked = False
                    choice.detail = f"the \u201c{app['origin']}\u201d Flatpak source isn't set up here"
            choices.append(choice)
        if already:
            notes.append(f"{already} of your Flatpak apps are already installed here.")
    return choices, notes


def reinstall_script(choices: list[AppChoice], log_path: Path | None = None) -> str:
    """A shell script that installs the chosen apps, showing each command; zypper and flatpak ask before changing."""
    q = shlex.quote
    picked = [c for c in choices if c.enabled and c.checked]
    commands: list[str] = []
    repos = list(dict.fromkeys(c.repo for c in picked if c.repo))
    for name, url in repos:
        if not name or any(ord(ch) < 32 for ch in name) or not URL_RE.match(url):
            continue
        alias = "carry-" + (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "repo")
        commands.append(f"sudo zypper addrepo --refresh --name {q(name)} {q(url)} {q(alias)}")
    if repos:
        commands.append("sudo zypper refresh")
    packages = [c.name for c in picked if c.kind in ("app", "package") and NAME_RE.match(c.name)]
    if packages:
        commands.append("sudo zypper install " + " ".join(q(n) for n in packages))
    flatpaks = [c for c in picked if c.kind == "flatpak" and NAME_RE.match(c.name) and NAME_RE.match(c.remote)]
    for installation in ("system", "user"):
        if any(c.add_flathub and c.installation == installation for c in flatpaks):
            commands.append(f"flatpak remote-add --if-not-exists --{installation} flathub {FLATHUB_REPO_FILE}")
        for remote in dict.fromkeys(c.remote for c in flatpaks if c.installation == installation):
            ids = [c.name for c in flatpaks if c.installation == installation and c.remote == remote]
            commands.append(f"flatpak install --{installation} {q(remote)} " + " ".join(q(i) for i in ids))
    lines = ["#!/bin/bash", "# Made by Chameleon Carry: reinstalls the apps you chose", "echo 'Chameleon Carry: "
             "reinstalling your apps. Answer the questions below; your password may be asked for.'"]
    if log_path:
        lines += [f"LOG={q(str(log_path))}",
                  'printf \'=== %s  Reinstall apps (terminal)\\n\' "$(date \'+%Y-%m-%d %H:%M:%S\')" >> "$LOG"']
    for command in commands:
        lines += ["echo", f"echo {q('$ ' + command)}", command]
        if log_path:
            lines += ["status=$?",
                      'printf \'    %s  exit %s: %s\\n\' "$(date \'+%H:%M:%S\')" "$status" ' + q(command) + ' >> "$LOG"']
    if log_path:
        lines.append('printf \'\\n\' >> "$LOG"')
    lines += ["echo", "read -r -p 'Finished. Press Enter to close this window. ' _", ""]
    return "\n".join(lines)


def terminal_command(argv: list[str]) -> list[str] | None:
    """A terminal that runs argv and stays attached until it closes."""
    for program, prefix in (("konsole", ["--nofork", "-e"]), ("gnome-terminal", ["--wait", "--"]),
                            ("kgx", ["--"]), ("xfce4-terminal", ["--disable-server", "-x"]), ("xterm", ["-e"])):
        if shutil.which(program):
            return [program, *prefix, *argv]
    return None


def read_software(path: Path) -> dict:
    try:
        with tarfile.open(path, "r:gz") as tar:
            member = tar.extractfile(SOFTWARE_MEMBER)
            data = json.loads(member.read()) if member else {}
    except (OSError, tarfile.TarError, KeyError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ----- reading a backup -----
class BackupError(Exception):
    pass


def read_manifest(path: Path) -> dict:
    try:
        with tarfile.open(path, "r:gz") as tar:
            member = tar.extractfile("manifest.json")
            manifest = json.loads(member.read()) if member else None
    except (OSError, tarfile.TarError, KeyError, ValueError) as error:
        raise BackupError(f"This isn't a Chameleon Carry backup, or it is damaged ({error}).") from error
    if not isinstance(manifest, dict) or manifest.get("app") != APP_NAME:
        raise BackupError("This isn't a Chameleon Carry backup.")
    if manifest.get("format", 0) > FORMAT:
        raise BackupError("This backup was made by a newer Chameleon Carry. Update Chameleon Carry first.")
    manifest["categories"] = [k for k in manifest.get("categories", []) if k in BY_KEY]
    return manifest


def link_allowed(rel: str, target: str) -> bool:
    """A symlink in a backup may only point within the folder it belongs to (icon themes use these)."""
    if target.startswith("/"):
        return False
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
    key = category_of(rel)
    return key is not None and any(resolved.startswith(p) for p in BY_KEY[key].paths if p.endswith("/")) \
        and category_of(resolved) == key


def rewrite_text(text: str, old_home: str, new_home: str, moved: dict[str, str]) -> str:
    for old, new in moved.items():
        for a, b in ((quote(old), quote(new)), (old, new)):
            text = text.replace(a, b)
    if old_home and old_home != new_home:
        text = re.sub(re.escape(old_home) + r"(?=[/\"',;\s]|$)", lambda _m: new_home, text, flags=re.M)
    return text


def should_rewrite(rel: str) -> bool:
    return rel.startswith(".config/") or rel.endswith(REWRITE_SUFFIXES)


# ----- the running desktop -----
class Desktop:
    """Stops and starts plasmashell and the activity manager around a restore, so they don't overwrite it."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and not os.environ.get("CHAMELEON_CARRY_NO_DESKTOP")
        self.stopped: list[tuple[str, str]] = []

    @staticmethod
    def _run(*args: str) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(list(args), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def stop(self, activities: bool) -> None:
        if not self.enabled:
            return
        units = [("plasma-plasmashell.service", "plasmashell")]
        if activities:
            units.append(("plasma-kactivitymanagerd.service", "kactivitymanagerd"))
        for unit, program in units:
            state = self._run("systemctl", "--user", "is-active", unit)
            if state and state.stdout.strip() == "active":
                self._run("systemctl", "--user", "stop", unit)
                self.stopped.append(("systemd", unit))
            elif (found := self._run("pgrep", "-u", str(os.getuid()), "-x", program)) and found.returncode == 0:
                self._run("kquitapp6", program)
                self.stopped.append(("program", program))
        time.sleep(1)

    def start(self) -> None:
        if not self.enabled:
            return
        for how, name in reversed(self.stopped):
            if how == "systemd":
                self._run("systemctl", "--user", "start", name)
            elif name == "plasmashell":
                try:
                    subprocess.Popen(["kstart", "plasmashell"], start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
        self.stopped.clear()
        self._run("dbus-send", "--session", "--type=method_call", "--dest=org.kde.KWin", "/KWin",
                  "org.kde.KWin.reconfigure")


def installed_widget(plugin: str, base: Path) -> bool:
    for folder in (base / ".local/share/plasma/plasmoids", Path("/usr/share/plasma/plasmoids")):
        if (folder / plugin).is_dir():
            return True
    return any((Path(d) / f"{plugin}.so").is_file() for d in
               ("/usr/lib64/qt6/plugins/plasma/applets", "/usr/lib/qt6/plugins/plasma/applets",
                "/usr/lib/x86_64-linux-gnu/qt6/plugins/plasma/applets"))


def missing_pieces(base: Path | None = None) -> list[str]:
    """Widgets and themes the restored settings use but this PC doesn't have."""
    base = base or home()
    missing = []
    applets = read_kconfig(base / ".config/plasma-org.kde.plasma.desktop-appletsrc")
    plugins = sorted({keys["plugin"] for keys in applets.values() if keys.get("plugin")})
    missing += [f"Widget: {p}" for p in plugins if not installed_widget(p, base)]
    globals_ = read_kconfig(base / ".config/kdeglobals")
    checks = (
        ("Icon theme", globals_.get("Icons", {}).get("Theme"), ("icons",), ""),
        ("Cursor theme", read_kconfig(base / ".config/kcminputrc").get("Mouse", {}).get("cursorTheme"),
         ("icons",), ""),
        ("Color scheme", globals_.get("General", {}).get("ColorScheme"), ("color-schemes",), ".colors"),
        ("Plasma style", read_kconfig(base / ".config/plasmarc").get("Theme", {}).get("name"),
         ("plasma/desktoptheme",), ""),
        ("Global theme", globals_.get("KDE", {}).get("LookAndFeelPackage"), ("plasma/look-and-feel",), ""),
    )
    for label, name, folders, suffix in checks:
        if not name:
            continue
        places = [base / ".local/share" / f / (name + suffix) for f in folders]
        places += [Path("/usr/share") / f / (name + suffix) for f in folders]
        if label == "Icon theme" or label == "Cursor theme":
            places.append(base / ".icons" / name)
        if not any(p.exists() for p in places):
            missing.append(f"{label}: {name}")
    return missing


# ----- restoring -----
def undo_folder(base: Path | None = None) -> Path:
    return (base or home()) / ".local/share/chameleon-carry"


def undo_file(base: Path | None = None) -> Path:
    return undo_folder(base) / "before-last-restore.tar.gz"


def restore_backup(path: Path, keys: list[str], make_undo: bool = True, desktop: Desktop | None = None,
                   base: Path | None = None, log=print) -> dict:
    """Restore these categories from a backup, and log it. Returns {"missing", "problems", "files", ...}."""
    base = base or home()
    title = "Restore" if make_undo else "Undo of the last restore"
    try:
        result = _restore_backup(path, keys, make_undo, desktop, base, log)
    except Exception as error:
        write_log(f"{title} FAILED", [f"Backup: {path}", f"Error: {error}"], base)
        raise
    manifest = result["manifest"]
    lines = [f"Backup: {path} (from {manifest.get('host', '?')}, {manifest.get('created', '?')}, "
             f"Plasma {manifest.get('plasma') or '?'})", f"Parts: {part_names(result['keys'])}"]
    if result["undo_saved"]:
        lines.append(f"Settings before the restore saved for Undo: {result['undo_saved']}")
    count = len(result["restored"])
    lines.append(f"Restored {count} file{'s' if count != 1 else ''}:")
    lines += ["  " + line for line in summarize_files(result["restored"])]
    lines += [f"Wallpaper: {old} -> {new}" for old, new in result["moved"].items()]
    if result["favorites"] is not None:
        lines.append(f"Menu favorites: {result['favorites']}")
    lines += [f"Removed (added by the restore being undone): ~/{rel}" for rel in result["removed"]]
    lines += [f"Problem: {p}" for p in result["problems"]]
    lines += [f"Missing on this PC: {m}" for m in result["missing"]]
    write_log(title, lines, base)
    return result


def _restore_backup(path: Path, keys: list[str], make_undo: bool, desktop: Desktop | None, base: Path,
                    log) -> dict:
    manifest = read_manifest(path)
    keys = [k for k in keys if k in manifest["categories"]]
    if not keys:
        raise BackupError("Nothing to restore: choose at least one part of the backup.")
    desktop = desktop or Desktop()
    problems: list[str] = []
    restored: list[str] = []
    removed: list[str] = []
    favorites: int | None = None
    undo_saved = ""
    moved: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="chameleon-carry-") as scratch, tarfile.open(path, "r:gz") as tar:
        scratch_dir = Path(scratch)
        wanted = {w["member"]: w for w in manifest.get("wallpapers", []) if w.get("category") in keys}
        members, files = [], []
        for member in tar.getmembers():
            name = member.name
            if name.startswith("home/"):
                rel = name[5:]
                if category_of(rel) not in keys or skipped(rel) or not (member.isfile() or member.issym()):
                    continue
                if member.issym() and not link_allowed(rel, member.linkname):
                    problems.append(f"Skipped a link that points outside its folder: {rel}")
                    continue
                members.append(member)
                files.append(rel)
            elif name in wanted and member.isfile():
                members.append(member)
            elif name == LINKS_MEMBER and "panels" in keys and member.isfile():
                members.append(member)
        log("Unpacking the backup…")
        tar.extractall(scratch_dir, members=members, filter="data")

        if make_undo:
            log("Saving your current settings, for Undo…")
            created = [rel for rel in files if not (base / rel).exists() and not (base / rel).is_symlink()]
            create_backup(keys, undo_file(base), {"created": created, "undo": True}, wallpapers=False, base=base)
            undo_saved = str(undo_file(base))

        log("Stopping the desktop for a moment…")
        desktop.stop(activities="panels" in keys)
        try:
            if wanted:
                folder = base / ".local/share/wallpapers/Chameleon Carry"
                folder.mkdir(parents=True, exist_ok=True)
                for member, info in wanted.items():
                    source = scratch_dir / member
                    if not source.exists():
                        continue
                    target = folder / source.name
                    if target.exists() and not _same_file(source, target):
                        target = folder / f"{source.stem}-{member.split('/')[1]}{source.suffix}"
                    shutil.copy2(source, target)
                    moved[info["original"]] = str(target)
            old_home = manifest.get("home", "")
            log("Restoring files…")
            for rel in files:
                source = scratch_dir / "home" / rel
                target = base / rel
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if source.is_symlink():
                        if target.is_symlink() or target.is_file():
                            target.unlink()
                        os.symlink(os.readlink(source), target)
                        restored.append(rel)
                        continue
                    if target.is_dir() and not target.is_symlink():
                        problems.append(f"Skipped {rel}: a folder has that name here")
                        continue
                    partial = target.with_name(target.name + ".carry-part")
                    if should_rewrite(rel) and source.stat().st_size <= REWRITE_LIMIT:
                        try:
                            text = source.read_text(encoding="utf-8")
                        except UnicodeDecodeError:
                            shutil.copy2(source, partial)
                        else:
                            partial.write_text(rewrite_text(text, old_home, str(base), moved), encoding="utf-8")
                            shutil.copystat(source, partial)
                    else:
                        shutil.copy2(source, partial)
                    if target.is_symlink():
                        target.unlink()
                    os.replace(partial, target)
                    restored.append(rel)
                except OSError as error:
                    problems.append(f"Couldn't restore {rel}: {error.strerror or error}")
            links = scratch_dir / LINKS_MEMBER
            if links.is_file():
                try:
                    rows = json.loads(links.read_text())
                    rows = [[rewrite_text(c, old_home, str(base), moved) for c in r] for r in rows]
                    if write_favorites(rows, base):
                        favorites = len(rows)
                    else:
                        problems.append("Menu favorites couldn't be restored (no activity database yet).")
                except ValueError:
                    problems.append("Menu favorites in the backup are damaged.")
            if manifest.get("undo"):
                for rel in manifest.get("created", []):
                    target = base / rel
                    if category_of(rel) in keys and (target.is_file() or target.is_symlink()):
                        target.unlink()
                        removed.append(rel)
        finally:
            log("Starting the desktop again…")
            desktop.start()
    if "fonts" in keys and desktop.enabled and shutil.which("fc-cache"):
        subprocess.Popen(["fc-cache"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"missing": missing_pieces(base) if "panels" in keys or "appearance" in keys else [],
            "problems": problems, "files": len(restored), "restored": restored, "removed": removed,
            "moved": moved, "favorites": favorites, "undo_saved": undo_saved, "manifest": manifest, "keys": keys}


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.is_file() and b.is_file() and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


# ----- the window -----
def run_gui() -> int:
    from PyQt6.QtCore import QThread, pyqtSignal
    from PyQt6.QtDBus import QDBusConnection, QDBusInterface
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QDesktopServices, QIcon, QTextCursor
    from PyQt6.QtCore import QProcess, Qt
    from PyQt6.QtWidgets import (
        QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
        QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QTabWidget, QTreeWidget,
        QTreeWidgetItem, QVBoxLayout, QWidget,
    )

    class Worker(QThread):
        step = pyqtSignal(str)
        done = pyqtSignal(object, str)

        def __init__(self, work) -> None:
            super().__init__()
            self.work = work

        def run(self) -> None:
            try:
                self.done.emit(self.work(self.step.emit), "")
            except Exception as error:  # noqa: BLE001 (any failure must reach the window)
                self.done.emit(None, str(error) or type(error).__name__)

    def muted(text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet("color: palette(placeholder-text);")
        return label

    class ReinstallDialog(QDialog):
        """The apps from the backup that this PC is missing, to tick and install."""

        def __init__(self, parent: QWidget, choices: list[AppChoice], notes: list[str]) -> None:
            super().__init__(parent)
            self.setWindowTitle("Reinstall Your Apps")
            self.resize(640, 560)
            self.choices = choices
            layout = QVBoxLayout(self)
            layout.addWidget(QLabel("These apps from the backup aren't installed on this PC. Tick the ones you want:"))
            self.tree = QTreeWidget()
            self.tree.setHeaderLabels(["App", "Note"])
            self.tree.setColumnWidth(0, 330)
            self.items: list[tuple[QTreeWidgetItem, AppChoice]] = []
            groups = (("app", "Apps (openSUSE packages)"), ("flatpak", "Flatpak apps"),
                      ("package", "Other packages (tools, libraries)"))
            for kind, heading in groups:
                members = [c for c in choices if c.kind == kind]
                if not members:
                    continue
                group = QTreeWidgetItem(self.tree, [f"{heading} ({len(members)})"])
                group.setFlags(group.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
                for choice in sorted(members, key=lambda c: c.title.lower()):
                    label = choice.title if choice.title == choice.name else f"{choice.title} ({choice.name})"
                    item = QTreeWidgetItem(group, [label, choice.detail])
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(0, Qt.CheckState.Checked if choice.checked else Qt.CheckState.Unchecked)
                    if not choice.enabled:
                        item.setDisabled(True)
                    self.items.append((item, choice))
                group.setExpanded(kind != "package")
            layout.addWidget(self.tree, 1)
            if not choices:
                layout.addWidget(QLabel("Nothing to do: every app in the backup is already installed here."))
            for note in notes:
                layout.addWidget(muted(note))
            layout.addWidget(muted("The installs run in a terminal window, where zypper and Flatpak show what they "
                                   "will do and ask before changing anything. A repository that's added asks you to "
                                   "trust its signing key."))
            buttons = QDialogButtonBox()
            self.install_button = buttons.addButton("Install Selected", QDialogButtonBox.ButtonRole.AcceptRole)
            self.install_button.setEnabled(any(c.enabled for c in choices))
            buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
            buttons.accepted.connect(self.accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)

        def picked(self) -> list[AppChoice]:
            for item, choice in self.items:
                choice.checked = item.checkState(0) == Qt.CheckState.Checked and choice.enabled
            return [c for c in self.choices if c.checked]

    class CarryWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle(APP_NAME)
            self.resize(720, 680)
            self.worker: Worker | None = None
            self.backup_path: Path | None = None
            self.manifest: dict | None = None

            central = QWidget()
            self.setCentralWidget(central)
            outer = QVBoxLayout(central)
            outer.setContentsMargins(20, 18, 20, 18)
            outer.setSpacing(12)
            title = QLabel(APP_NAME)
            font = title.font()
            font.setPointSizeF(font.pointSizeF() * 1.8)
            font.setBold(True)
            title.setFont(font)
            outer.addWidget(title)
            outer.addWidget(muted("Bring your Plasma desktop to a fresh install or another PC"))

            self.tabs = QTabWidget()
            outer.addWidget(self.tabs, 1)
            self.tabs.addTab(self.backup_page(), "Back Up")
            self.tabs.addTab(self.restore_page(), "Restore")
            self.tabs.addTab(self.log_page(), "Log")

            self.progress = QProgressBar()
            self.progress.setRange(0, 0)
            self.progress.hide()
            outer.addWidget(self.progress)
            self.status = QLabel()
            self.status.setWordWrap(True)
            outer.addWidget(self.status)
            outer.addWidget(muted(f"{APP_NAME} {VERSION} · part of Chameleon Tweaks · backups never contain "
                                  "passwords, KDE Connect keys, recent-files history or monitor layouts"))
            self.refresh_undo()

        def log_page(self) -> QWidget:
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.addWidget(muted("Every backup, restore, undo and app reinstall is recorded here, with file and "
                                   "app names only."))
            path_label = QLabel(str(log_file()))
            path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(path_label)
            row = QHBoxLayout()
            self.log_button = QPushButton("Show Log")
            self.log_button.clicked.connect(self.show_log)
            row.addWidget(self.log_button)
            folder = QPushButton("Open Folder")
            folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_file().parent))))
            row.addWidget(folder)
            row.addStretch(1)
            layout.addLayout(row)
            self.log_view = QPlainTextEdit()
            self.log_view.setReadOnly(True)
            self.log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            self.log_view.hide()
            layout.addWidget(self.log_view, 1)
            self.log_spacer = QWidget()
            layout.addWidget(self.log_spacer, 1)
            return page

        def show_log(self) -> None:
            try:
                text = log_file().read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = "Nothing logged yet."
            self.log_view.setPlainText(text)
            self.log_view.moveCursor(QTextCursor.MoveOperation.End)
            self.log_view.show()
            self.log_spacer.hide()
            self.log_button.setText("Refresh")

        # ----- pages -----
        def category_grid(self, sizes: dict[str, str] | None, keys) -> tuple[QFrame, dict[str, QCheckBox]]:
            frame = QFrame()
            frame.setFrameShape(QFrame.Shape.StyledPanel)
            grid = QGridLayout(frame)
            grid.setColumnStretch(1, 1)
            boxes = {}
            for row, category in enumerate(BY_KEY[k] for k in keys):
                box = QCheckBox(category.title)
                box.setChecked(True)
                boxes[category.key] = box
                grid.addWidget(box, row * 2, 0, 1, 2)
                if sizes is not None:
                    grid.addWidget(muted(sizes.get(category.key, "")), row * 2, 2)
                hint = muted(category.description)
                hint.setContentsMargins(24, 0, 0, 4)
                grid.addWidget(hint, row * 2 + 1, 0, 1, 3)
            return frame, boxes

        def backup_page(self) -> QWidget:
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.addWidget(QLabel("Choose what to take along:"))
            sizes = {k: human_size(size_of(collect([k]))) for k in FILE_KEYS}
            sizes[SOFTWARE.key] = "a list"
            frame, self.backup_boxes = self.category_grid(sizes, [c.key for c in CATEGORIES])
            layout.addWidget(frame)
            layout.addWidget(muted("Wallpapers you picked from your own folders are included. Widgets and themes "
                                   "installed as system packages aren't copied: the restore lists any that the "
                                   "other PC is missing."))
            layout.addStretch(1)
            row = QHBoxLayout()
            row.addStretch(1)
            self.save_button = QPushButton("Save Backup…")
            self.save_button.setDefault(True)
            self.save_button.clicked.connect(self.save_backup)
            row.addWidget(self.save_button)
            layout.addLayout(row)
            return page

        def restore_page(self) -> QWidget:
            page = QWidget()
            layout = QVBoxLayout(page)
            row = QHBoxLayout()
            self.open_button = QPushButton("Open Backup…")
            self.open_button.clicked.connect(self.open_backup)
            row.addWidget(self.open_button)
            self.backup_label = QLabel("No backup opened.")
            self.backup_label.setWordWrap(True)
            row.addWidget(self.backup_label, 1)
            layout.addLayout(row)
            self.restore_frame, self.restore_boxes = self.category_grid(None, FILE_KEYS)
            self.restore_frame.setEnabled(False)
            layout.addWidget(self.restore_frame)
            self.warning = QLabel()
            self.warning.setWordWrap(True)
            self.warning.setStyleSheet("color: #c0392b;")
            self.warning.hide()
            layout.addWidget(self.warning)
            layout.addWidget(muted("Your current settings are saved first, so Undo can bring them back. The desktop "
                                   "restarts for a moment during the restore; log out and back in afterwards so "
                                   "everything takes effect. Restore only backups you made yourself."))
            layout.addStretch(1)
            buttons = QHBoxLayout()
            self.undo_button = QPushButton("Undo Last Restore")
            self.undo_button.clicked.connect(self.undo_restore)
            buttons.addWidget(self.undo_button)
            buttons.addStretch(1)
            self.apps_button = QPushButton("Reinstall Apps…")
            self.apps_button.setEnabled(False)
            self.apps_button.setToolTip("Install the apps from the backup that this PC doesn't have")
            self.apps_button.clicked.connect(self.reinstall_apps)
            buttons.addWidget(self.apps_button)
            self.restore_button = QPushButton("Restore…")
            self.restore_button.setEnabled(False)
            self.restore_button.clicked.connect(self.confirm_restore)
            buttons.addWidget(self.restore_button)
            layout.addLayout(buttons)
            return page

        # ----- helpers -----
        def busy(self) -> bool:
            return self.worker is not None and self.worker.isRunning()

        def set_busy(self, busy: bool) -> None:
            self.progress.setVisible(busy)
            for widget in (self.save_button, self.open_button, self.tabs.tabBar()):
                widget.setEnabled(not busy)
            self.restore_button.setEnabled(not busy and self.manifest is not None and bool(
                set(self.manifest["categories"]) & set(FILE_KEYS)))
            self.apps_button.setEnabled(not busy and self.manifest is not None
                                        and SOFTWARE.key in self.manifest["categories"])
            self.refresh_undo()

        def refresh_undo(self) -> None:
            self.undo_button.setEnabled(undo_file().is_file() and not self.busy())

        def start(self, work, finished) -> None:
            self.worker = Worker(work)
            self.worker.step.connect(self.status.setText)
            self.worker.done.connect(finished)
            self.set_busy(True)
            self.worker.start()

        def closeEvent(self, event) -> None:  # noqa: N802 (Qt name)
            if self.busy():
                QMessageBox.information(self, APP_NAME, "Wait until Chameleon Carry has finished.")
                event.ignore()
                return
            event.accept()

        # ----- back up -----
        def save_backup(self) -> None:
            keys = [k for k, box in self.backup_boxes.items() if box.isChecked()]
            if not keys:
                QMessageBox.information(self, APP_NAME, "Choose at least one thing to back up.")
                return
            name, _ = QFileDialog.getSaveFileName(self, "Save the backup", str(home() / default_backup_name()),
                                                  "Chameleon Carry backup (*.tar.gz)")
            if not name:
                return
            path = Path(name if name.endswith(".tar.gz") else name + ".tar.gz")

            def work(log):
                log("Saving the backup…")
                return create_backup(keys, path)

            def finished(manifest, error):
                self.set_busy(False)
                if error:
                    self.status.setText("")
                    write_log("Backup FAILED", [f"File: {path}", f"Error: {error}"])
                    QMessageBox.critical(self, APP_NAME, f"The backup failed: {error}")
                    return
                size = human_size(path.stat().st_size)
                self.status.setText(f"Saved {path} ({size}). Copy it to the other PC, for example on a USB "
                                    "drive, and open it there with Chameleon Carry › Restore.")
            self.start(work, finished)

        # ----- restore -----
        def open_backup(self) -> None:
            name, _ = QFileDialog.getOpenFileName(self, "Open a backup", str(home()),
                                                  "Chameleon Carry backup (*.tar.gz)")
            if not name:
                return
            try:
                manifest = read_manifest(Path(name))
            except BackupError as error:
                QMessageBox.warning(self, APP_NAME, str(error))
                return
            self.backup_path, self.manifest = Path(name), manifest
            self.backup_label.setText(f"{Path(name).name}\nFrom {manifest.get('host', 'another PC')}, "
                                      f"{manifest.get('created', '')}, Plasma {manifest.get('plasma') or '?'}")
            for key, box in self.restore_boxes.items():
                present = key in manifest["categories"]
                box.setEnabled(present)
                box.setChecked(present)
                box.setToolTip("" if present else "This backup doesn't include it.")
            self.restore_frame.setEnabled(True)
            here, there = version_tuple(plasma_version()), version_tuple(manifest.get("plasma", ""))
            if here and there and there > here:
                self.warning.setText(f"This backup is from a newer Plasma ({manifest['plasma']}) than this PC's. "
                                     "Some settings may not work here; update this PC first if you can.")
                self.warning.show()
            else:
                self.warning.hide()
            self.set_busy(False)

        def reinstall_apps(self) -> None:
            path = self.backup_path
            if path is None:
                return

            def work(log):
                log("Checking which of your apps this PC is missing…")
                software = read_software(path)
                if not software:
                    raise BackupError("The app list in this backup is missing or damaged.")
                return plan_reinstall(software)

            def finished(result, error):
                self.set_busy(False)
                self.status.setText("")
                if error:
                    write_log("Reinstall apps FAILED", [f"Backup: {path}", f"Error: {error}"])
                    QMessageBox.critical(self, APP_NAME, f"Couldn't read the app list: {error}")
                    return
                choices, notes = result
                dialog = ReinstallDialog(self, choices, notes)
                if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.picked():
                    return
                self.run_reinstall(choices)
            self.start(work, finished)

        def run_reinstall(self, choices: list[AppChoice]) -> None:
            picked = [c for c in choices if c.enabled and c.checked]
            lines = [f"Backup: {self.backup_path}", f"Chose {len(picked)} apps:"]
            lines += [f"  {c.title} ({c.name}, {'Flatpak ' + c.installation if c.kind == 'flatpak' else 'openSUSE'})"
                      + (f" - {c.detail}" if c.detail else "") for c in picked]
            lines.append("The results of each command are logged below when the terminal window finishes.")
            write_log("Reinstall apps", lines)
            script = reinstall_script(choices, log_file())
            folder = Path(os.environ.get("XDG_CACHE_HOME") or home() / ".cache") / "chameleon-carry"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "reinstall-apps.sh"
            path.write_text(script, encoding="utf-8")
            path.chmod(0o700)
            command = terminal_command(["bash", str(path)])
            if command and QProcess.startDetached(command[0], command[1:]):
                self.status.setText("The installs are running in the terminal window.")
                return
            dialog = QDialog(self)
            dialog.setWindowTitle("Reinstall Your Apps")
            dialog.resize(640, 400)
            layout = QVBoxLayout(dialog)
            layout.addWidget(QLabel("No terminal program was found. Run these commands in a terminal:"))
            text = QPlainTextEdit(script)
            text.setReadOnly(True)
            layout.addWidget(text)
            close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            close.rejected.connect(dialog.reject)
            layout.addWidget(close)
            dialog.exec()

        def confirm_restore(self) -> None:
            keys = [k for k, box in self.restore_boxes.items() if box.isChecked() and box.isEnabled()]
            if not keys or not self.backup_path:
                QMessageBox.information(self, APP_NAME, "Choose at least one thing to restore.")
                return
            names = ", ".join(BY_KEY[k].title.lower() for k in keys)
            answer = QMessageBox.question(
                self, APP_NAME, f"Restore {names} from this backup?\n\nYour current settings are saved first, so "
                "you can undo it. The desktop disappears for a few seconds while the files are replaced.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:
                return
            path = self.backup_path
            self.start(lambda log: restore_backup(path, keys, log=log), self.restore_finished)

        def undo_restore(self) -> None:
            path = undo_file()
            try:
                manifest = read_manifest(path)
            except BackupError as error:
                QMessageBox.warning(self, APP_NAME, str(error))
                return
            answer = QMessageBox.question(
                self, APP_NAME, f"Put back the settings from before the last restore ({manifest.get('created')})?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:
                return
            keys = manifest["categories"]
            self.start(lambda log: restore_backup(path, keys, make_undo=False, log=log), self.restore_finished)

        def restore_finished(self, result, error) -> None:
            self.set_busy(False)
            if error:
                self.status.setText("")
                QMessageBox.critical(self, APP_NAME, f"The restore failed: {error}")
                return
            self.status.setText(f"Restored {result['files']} files.")
            text = "Done. Log out and back in so that everything takes effect, such as shortcuts and window settings."
            details = []
            if result["missing"]:
                details.append("Not installed on this PC (install them, or pick others in System Settings):\n  • "
                               + "\n  • ".join(result["missing"]))
            if result["problems"]:
                details.append("\n".join(result["problems"]))
            box = QMessageBox(self)
            box.setWindowTitle(APP_NAME)
            box.setIcon(QMessageBox.Icon.Information)
            box.setText(text)
            if details:
                box.setInformativeText("\n\n".join(details))
            logout = box.addButton("Log Out Now", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is logout:
                QDBusInterface("org.kde.LogoutPrompt", "/LogoutPrompt", "org.kde.LogoutPrompt",
                               QDBusConnection.sessionBus()).call("promptLogout")

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("Gumshoe.Tech")
    app.setDesktopFileName("chameleon-carry")
    app.setWindowIcon(QIcon.fromTheme("chameleon-carry", QIcon.fromTheme("document-save")))
    window = CarryWindow()
    window.show()
    return app.exec()


def main(argv: list[str]) -> int:
    if os.geteuid() == 0:
        print("Run Chameleon Carry as your own user, not as root: it works on your desktop settings.")
        return 1
    return run_gui()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
