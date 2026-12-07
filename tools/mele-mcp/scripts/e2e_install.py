"""What is installed in the game, and a way to put it back: hashes of a DLC folder, M3's install record, and an archive
of the installed build that ME3Tweaks Mod Manager can install again.

  e2e_install.py dlc-files FOLDER            prints the folder's hash (64 hex) and its file count
  e2e_install.py metacmm FILE                prints M3's install record as JSON
  e2e_install.py archive DLC_DIR TEMPLATE DEST [--force]
  e2e_install.py compare FOLDER_A FOLDER_B
  e2e_install.py le-dir
  e2e_install.py --selftest

dlc_files hashes the lines "relpath TAB size TAB sha256 LF" of every regular file under a folder, sorted by relpath in
byte order, with a top-level _metacmm.txt (written by M3 at install) left out. The same lines come out of
  find . -type f ! -path ./_metacmm.txt -print0 | LC_ALL=C sort -z
in bash, so a mod's build script and this file agree. Nothing here writes into the game folder: archive_installed
only reads the installed DLC folder.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

BUILD_ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "build.env")
METACMM = "_metacmm.txt"
ARCHIVE_JSON = "archive.json"
STEAM_KEY = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 1328670"
BIOWARE_KEY = r"HKLM\SOFTWARE\BioWare"
CHUNK = 1 << 20


class ArchiveError(Exception):
    """The installed build cannot be archived (or an archive is not what it claims to be)."""


# ---- where the game is ----

def read_settings():
    """The MELE_* variables of build.env, overridden by the environment (bash reads the file, as scenario.settings)."""
    found = {}
    if os.path.isfile(BUILD_ENV):
        try:
            out = subprocess.run(["bash", "-c", 'set -a; . "$1" > /dev/null || exit; exec env -0', "bash", BUILD_ENV],
                                 stdout=subprocess.PIPE, check=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError) as e:
            raise ArchiveError(f"cannot read {os.path.normpath(BUILD_ENV)} with bash: {e}")
        for item in out.decode("utf-8", "replace").split("\0"):
            key, sep, value = item.partition("=")
            if sep and key.startswith("MELE_"):
                found[key] = value
    found.update((k, v) for k, v in os.environ.items() if k.startswith("MELE_"))
    return found


def wsl_path(path):
    """C:\\x or C:/x as /mnt/c/x; a UNC path through wslpath -u; anything else as given."""
    m = re.match(r"^([A-Za-z]):[\\/]?(.*)$", path)
    if m:
        return "/mnt/" + m.group(1).lower() + ("/" + m.group(2).replace("\\", "/") if m.group(2) else "")
    if path.startswith("\\\\"):
        try:
            return subprocess.run(["wslpath", "-u", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  check=True, timeout=30).stdout.decode("utf-8", "replace").strip()
        except (OSError, subprocess.SubprocessError):
            return path
    return path


def _reg_values(key, value=None, view="64"):
    """reg.exe query output lines (decoded loosely: the console code page is not UTF-8); [] when it fails."""
    args = ["reg.exe", "query", key] + (["/v", value] if value else []) + [f"/reg:{view}"]
    try:
        out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return out.decode("utf-8", "replace").splitlines()


def _reg_dir(lines, value):
    for line in lines:
        m = re.match(r"^\s+" + re.escape(value) + r"\s+REG_(?:EXPAND_)?SZ\s+(.+?)\s*$", line, re.I)
        if m:
            return m.group(1)
    return None


def _registry_le_dir():
    """The game folder from the registry, as the server finds it: BioWare's 'Install Dir', then Steam's entry."""
    for view in ("64", "32"):
        for line in _reg_values(BIOWARE_KEY, view=view):
            sub = line.strip()
            if sub.lower().endswith("legendary edition") and "\ufffd" not in sub:
                found = _reg_dir(_reg_values(sub, "Install Dir", view), "Install Dir")
                if found and os.path.isdir(os.path.join(wsl_path(found), "Game", "ME1")):
                    return found
    for view in ("64", "32"):
        found = _reg_dir(_reg_values(STEAM_KEY, "InstallLocation", view), "InstallLocation")
        if found and os.path.isdir(os.path.join(wsl_path(found), "Game", "ME1")):
            return found
    return None


def le_dir(settings=None):
    """The Legendary Edition folder as a WSL path: MELE_LE_DIR (settings, else the environment and build.env), else
    the registry. Raises ArchiveError when none of them names a folder with Game/ME1."""
    s = settings if settings is not None else read_settings()
    raw = (s.get("MELE_LE_DIR") or "").strip() or _registry_le_dir()
    if not raw:
        raise ArchiveError("the game folder is unknown: set MELE_LE_DIR (environment or build.env)")
    path = wsl_path(raw).rstrip("/") or "/"
    if not os.path.isdir(os.path.join(path, "Game", "ME1")):
        raise ArchiveError(f"{raw} has no Game/ME1 folder")
    return path


def dlc_dir(dlc, le=None):
    return os.path.join(le or le_dir(), "Game", "ME1", "BioGame", "DLC", dlc)


# ---- hashes ----

def _sha256_md5(path):
    sha, md = hashlib.sha256(), hashlib.md5()
    size = 0
    with open(path, "rb") as f:
        while True:
            block = f.read(CHUNK)
            if not block:
                break
            sha.update(block)
            md.update(block)
            size += len(block)
    return sha.hexdigest(), md.hexdigest(), size


def md5(path):
    return _sha256_md5(path)[1]


def _walk_files(root):
    """(rel bytes, full path) of every regular file under root; symlinks are skipped, as find -type f does."""
    out, stack = [], [b""]
    broot = os.fsencode(root)
    while stack:
        rel = stack.pop()
        with os.scandir(os.path.join(broot, rel) if rel else broot) as it:
            for e in it:
                r = rel + b"/" + e.name if rel else e.name
                if e.is_dir(follow_symlinks=False):
                    stack.append(r)
                elif e.is_file(follow_symlinks=False):
                    out.append((r, e.path))
    return out


def dlc_files(folder):
    """{"sha256", "count", "files": [[rel, size, sha256], ...]} of a folder (see the module doc for the line format)."""
    if not os.path.isdir(folder):
        raise ArchiveError(f"{folder} is not a folder")
    rows = []
    for rel, full in _walk_files(folder):
        if rel == METACMM.encode():
            continue
        sha, _, size = _sha256_md5(full)
        rows.append((rel, size, sha))
    rows.sort(key=lambda r: r[0])
    h = hashlib.sha256()
    for rel, size, sha in rows:
        h.update(rel + b"\t" + str(size).encode() + b"\t" + sha.encode() + b"\n")
    return {"sha256": h.hexdigest(), "count": len(rows),
            "files": [[os.fsdecode(rel), size, sha] for rel, size, sha in rows]}


def compare(folder_a, folder_b):
    """Plain lines naming each difference between two folders' files ([] when the files, sizes and contents are the
    same); a top-level _metacmm.txt is ignored on both sides."""
    a, b = ({rel: (size, sha) for rel, size, sha in dlc_files(x)["files"]} for x in (folder_a, folder_b))
    out = []
    for rel in sorted(set(a) | set(b), key=os.fsencode):
        if rel not in b:
            out.append(f"{rel} is only in the first folder")
        elif rel not in a:
            out.append(f"{rel} is only in the second folder")
        elif a[rel] != b[rel]:
            sizes = f"{a[rel][0]} bytes and {b[rel][0]} bytes" if a[rel][0] != b[rel][0] else "same size"
            out.append(f"{rel} has different contents ({sizes})")
    return out


# ---- mod and install records ----

def _ini_sections(path):
    """{section lower: {key lower: value}} of an ini file; later keys win; no interpolation."""
    out, cur = {}, None
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s or s[0] in ";#":
                continue
            m = re.match(r"^\[(.+)\]$", s)
            if m:
                cur = out.setdefault(m.group(1).strip().lower(), {})
            elif cur is not None and "=" in s:
                k, _, v = s.partition("=")
                cur[k.strip().lower()] = v.strip()
    return out


def _split_list(value):
    return [x.strip() for x in re.split(r"[;,]", value or "") if x.strip()]


def mod_dlcs(mod_folder):
    """The DLC folder names of a mod folder's moddesc.ini [CUSTOMDLC] sourcedirs."""
    path = os.path.join(mod_folder, "moddesc.ini")
    if not os.path.isfile(path):
        raise ArchiveError(f"{mod_folder} has no moddesc.ini")
    return _split_list(_ini_sections(path).get("customdlc", {}).get("sourcedirs"))


def read_stamp(path):
    """The key=value lines of a build.stamp ('#' lines and blank lines skipped)."""
    out = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, _, v = s.partition("=")
                out[k.strip()] = v.strip()
    return out


def _utc_iso_ns(ns):
    t = datetime.datetime.fromtimestamp(ns // 1_000_000_000, datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S") + f".{(ns // 1_000_000) % 1000:03d}Z"


def read_metacmm(path):
    """M3's install record: name, version, M3 build, then [KEY]value lines. install_utc is the file's last-write time
    in UTC: the INSTALLTIME ticks are local time, so they are kept raw and never compared."""
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        lines = [x.rstrip("\r\n") for x in f]
    keys, plain = {}, []
    for line in lines:
        m = re.match(r"^\[([A-Za-z0-9_]+)\](.*)$", line)
        if m:
            keys[m.group(1).upper()] = m.group(2).strip()
        else:
            plain.append(line.strip())
    plain += [""] * 3
    return {"name": plain[0], "version": plain[1], "m3_build": plain[2],
            "source_moddesc": keys.get("SOURCEMODDESC", ""), "source_hash": keys.get("SOURCEMODDESCHASH", "").lower(),
            "install_ticks_local": keys.get("INSTALLTIME", ""), "install_utc": _utc_iso_ns(os.stat(path).st_mtime_ns)}


# ---- the archive of the build installed now ----

def _safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    return name or "mod"


def _copy_tree(src, dst):
    """A plain copy (contents, then the times when the file system allows them)."""
    os.makedirs(dst)
    for e in os.scandir(src):
        target = os.path.join(dst, e.name)
        if e.is_dir(follow_symlinks=False):
            _copy_tree(e.path, target)
        elif e.is_file(follow_symlinks=False):
            _copy_file(e.path, target)


def _copy_file(src, dst):
    shutil.copyfile(src, dst)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass  # drvfs may refuse modes; the contents are what count


def _write_json(path, data):
    """Beside the target, flushed, then moved over it."""
    tmp = path + f".tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _read_archive(key_dir):
    try:
        with open(os.path.join(key_dir, ARCHIVE_JSON), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _aside(path, why):
    """Moves a folder out of the way (never deletes it) and returns where it went."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = f"{path}.{why}-{stamp}-{os.getpid()}"
    os.replace(path, target)
    return target


def _template_parts(template):
    """(moddesc sections, [(rel, is_dir)]) of what the archive takes from the template besides the DLC folder:
    moddesc.ini, the [UPDATES] additional deployment folders and files, and LICENSE/ and README.txt when present."""
    moddesc = os.path.join(template, "moddesc.ini")
    if not os.path.isfile(moddesc):
        raise ArchiveError(f"the template {template} has no moddesc.ini")
    ini = _ini_sections(moddesc)
    upd = ini.get("updates", {})
    parts = [("moddesc.ini", False)]
    for rel in _split_list(upd.get("additionaldeploymentfolders")):
        if not os.path.isdir(os.path.join(template, rel)):
            raise ArchiveError(f"the template lacks the folder {rel} its moddesc.ini names")
        parts.append((rel, True))
    for rel in _split_list(upd.get("additionaldeploymentfiles")):
        if not os.path.isfile(os.path.join(template, rel)):
            raise ArchiveError(f"the template lacks the file {rel} its moddesc.ini names")
        parts.append((rel, False))
    for rel, is_dir in (("LICENSE", True), ("README.txt", False)):
        full = os.path.join(template, rel)
        if (rel, is_dir) not in parts and (os.path.isdir(full) if is_dir else os.path.isfile(full)):
            parts.append((rel, is_dir))
    return ini, parts


def archive_installed(dlc_dir_path, template_mod_folder, dest_root, force=False):
    """A complete M3 mod folder of the build installed now, at <dest_root>/<key>/<mod name>, with archive.json beside
    it. key = <yyyymmdd of the install, UTC>-<first 8 hex of the DLC hash>. The template (a dist mod folder of the same
    mod) gives moddesc.ini, LICENSE/ and README.txt; its moddesc must be the one the install record names (md5), unless
    force. An existing complete archive with the same hash is reused after a re-hash of its DLC copy."""
    dlc_dir_path = os.path.normpath(dlc_dir_path)
    dlc = os.path.basename(dlc_dir_path)
    installed = dlc_files(dlc_dir_path)
    if not installed["count"]:
        raise ArchiveError(f"{dlc_dir_path} holds no files")
    meta_path = os.path.join(dlc_dir_path, METACMM)
    meta = read_metacmm(meta_path) if os.path.isfile(meta_path) else None
    ini, parts = _template_parts(template_mod_folder)
    moddesc_md5 = md5(os.path.join(template_mod_folder, "moddesc.ini"))
    problems = []
    if meta is None:
        problems.append(f"{dlc_dir_path} has no {METACMM}, so its moddesc is unknown")
    elif meta["source_hash"] != moddesc_md5:
        problems.append(f"the template's moddesc.ini (md5 {moddesc_md5}) is not the one installed "
                        f"(md5 {meta['source_hash'] or 'missing'})")
    custom = ini.get("customdlc", {})
    sources, dests = _split_list(custom.get("sourcedirs")), _split_list(custom.get("destdirs"))
    dests = dests if len(dests) == len(sources) else sources
    if dlc not in dests:
        raise ArchiveError(f"the template's moddesc.ini does not install {dlc} (it installs {', '.join(dests) or 'nothing'})")
    if len(sources) != 1:
        problems.append(f"the template's mod has {len(sources)} DLC folders; the archive would hold only {dlc}")
    if problems and not force:
        raise ArchiveError("; ".join(problems))
    source_dir = sources[dests.index(dlc)]
    mod_name = _safe_name(ini.get("modinfo", {}).get("modname") or (meta or {}).get("name")
                          or os.path.basename(os.path.normpath(template_mod_folder)))
    if meta:
        day = meta["install_utc"][:10].replace("-", "")
    else:
        day = _utc_iso_ns(os.stat(dlc_dir_path).st_mtime_ns)[:10].replace("-", "")
    key = f"{day}-{installed['sha256'][:8]}"
    key_dir = os.path.join(dest_root, key)
    result = {"path": os.path.join(key_dir, mod_name), "key": key, "dlc_sha256": installed["sha256"],
              "moddesc_md5": moddesc_md5, "reused": False}

    if os.path.lexists(key_dir):
        old = _read_archive(key_dir)
        if old and old.get("dlc_sha256") != installed["sha256"]:
            raise ArchiveError(f"{key_dir} holds another build (dlc hash {old.get('dlc_sha256')})")
        copy_dir = os.path.join(key_dir, old.get("mod_folder", mod_name), old.get("dlc_folder", source_dir)) if old else None
        if old and os.path.isdir(copy_dir) and dlc_files(copy_dir)["sha256"] == installed["sha256"]:
            result.update(path=os.path.join(key_dir, old.get("mod_folder", mod_name)),
                          moddesc_md5=old.get("moddesc_md5", moddesc_md5), reused=True)
            return result
        # An incomplete or damaged archive goes aside (nothing is deleted), then a fresh one is made.
        _aside(key_dir, "incomplete" if not old else "damaged")

    os.makedirs(dest_root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=f"{key}.tmp-", dir=dest_root)
    try:
        mod_dir = os.path.join(tmp, mod_name)
        os.makedirs(mod_dir)
        for rel, is_dir in parts:
            src, dst = os.path.join(template_mod_folder, rel), os.path.join(mod_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _copy_tree(src, dst) if is_dir else _copy_file(src, dst)
        copy = os.path.join(mod_dir, source_dir)
        _copy_tree(dlc_dir_path, copy)
        meta_copy = os.path.join(copy, METACMM)
        if os.path.exists(meta_copy):
            os.remove(meta_copy)  # M3 writes its own at install
        if md5(os.path.join(mod_dir, "moddesc.ini")) != moddesc_md5:
            raise ArchiveError("the copied moddesc.ini differs from the template's")
        got = dlc_files(copy)
        if got["sha256"] != installed["sha256"]:
            diff = compare(dlc_dir_path, copy)
            raise ArchiveError(f"the copy of {dlc} differs from the installed folder: {'; '.join(diff[:5]) or 'hash'}")
        _write_json(os.path.join(tmp, ARCHIVE_JSON), {
            "protocol": 1, "key": key, "mod_folder": mod_name, "dlc": dlc, "dlc_folder": source_dir,
            "dlc_sha256": installed["sha256"], "count": installed["count"], "files": installed["files"],
            "moddesc_md5": moddesc_md5, "forced": bool(problems), "problems": problems,
            "install": meta, "archived_utc": _utc_iso_ns(time.time_ns()),
            "parts": [rel for rel, _ in parts]})
        os.replace(tmp, key_dir)
    finally:
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
    return result


# ---- self-test ----

def selftest():
    fails = []

    def ok(cond, what):
        print(("ok   " if cond else "FAIL ") + what)
        if not cond:
            fails.append(what)

    def put(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    with tempfile.TemporaryDirectory(prefix="e2e_install-") as root:
        # dlc_files: the line format, the order, the exclusions
        dlc = os.path.join(root, "le", "Game", "ME1", "BioGame", "DLC", "DLC_MOD_Test")
        files = {"AutoLoad.ini": b"[Packages]\n", "CookedPCConsole/Startup_MOD_Test.pcc": b"\x00\x01pcc",
                 "CookedPCConsole/a b.pcc": b"space", "a-b.txt": b"dash", "a/b.txt": b"slash",
                 "CookedPCConsole/_metacmm.txt": b"nested counts", "Caf\u00e9.ini": "\u00e9".encode()}
        for rel, data in files.items():
            put(os.path.join(dlc, rel), data)
        put(os.path.join(dlc, METACMM), "\n".join([
            "Test Mod", "1.0", "143", "", "[MDFEATURELEVEL]9.2",
            "[SOURCEMODDESC]\\\\wsl.localhost\\x\\dist\\Test Mod\\moddesc.ini",
            "[SOURCEMODDESCHASH]PLACEHOLDER", "[INSTALLTIME]639320597025283299", ""]).encode())
        want_rows = sorted(((rel.encode(), len(d), hashlib.sha256(d).hexdigest()) for rel, d in files.items()),
                           key=lambda r: r[0])
        want = hashlib.sha256(b"".join(r + b"\t" + str(s).encode() + b"\t" + h.encode() + b"\n"
                                       for r, s, h in want_rows)).hexdigest()
        got = dlc_files(dlc)
        ok(got["sha256"] == want and got["count"] == len(files), "dlc_files: line format, byte order, count")
        ok([r[0] for r in got["files"]][:3] == ["AutoLoad.ini", "Caf\u00e9.ini", "CookedPCConsole/Startup_MOD_Test.pcc"],
           "dlc_files: byte order (uppercase first, then the rest)")
        rels = [r[0] for r in got["files"]]
        ok(METACMM not in rels and "CookedPCConsole/_metacmm.txt" in rels, "top-level _metacmm.txt out, nested in")
        ok(rels.index("a-b.txt") < rels.index("a/b.txt"), "a-b before a/b, as LC_ALL=C sort")
        if shutil.which("bash") and shutil.which("sha256sum"):
            script = ("cd \"$1\" && find . -type f ! -path ./_metacmm.txt -print0 | LC_ALL=C sort -z | "
                      "while IFS= read -r -d '' f; do printf '%s\\t%s\\t%s\\n' \"${f#./}\" \"$(stat -c %s \"$f\")\" "
                      "\"$(sha256sum < \"$f\" | cut -c1-64)\"; done | sha256sum | cut -c1-64")
            bash = subprocess.run(["bash", "-c", script, "bash", dlc], stdout=subprocess.PIPE,
                                  env=dict(os.environ, LC_ALL="C")).stdout.decode().strip()
            ok(bash == got["sha256"], "same hash as the bash find | sort -z pipeline")
        else:
            print("skip bash comparison: no bash or sha256sum")

        # metacmm: the UTC time comes from the file, never the local ticks
        mt = os.path.join(dlc, METACMM)
        ns = int(datetime.datetime(2026, 12, 5, 8, 28, 22, 528000, datetime.timezone.utc).timestamp()) * 10**9 + 528 * 10**6
        os.utime(mt, ns=(ns, ns))
        m = read_metacmm(mt)
        ok(_utc_iso_ns(ns) == "2026-12-05T08:28:22.528Z", "UTC time with milliseconds")
        # drvfs keeps whole seconds for a time set by utime (M3's own writes keep the fraction)
        ok(m["install_utc"] in ("2026-12-05T08:28:22.528Z", "2026-12-05T08:28:22.000Z")
           and m["name"] == "Test Mod" and m["version"] == "1.0"
           and m["install_ticks_local"] == "639320597025283299" and m["source_moddesc"].endswith("moddesc.ini"),
           "read_metacmm: name, version, ticks raw, install_utc from the mtime")

        # stamp, moddesc, paths
        stamp = os.path.join(root, "build.stamp")
        put(stamp, b"# comment\nmodver=1.0\nmod_commit=abc\n\nfiles=x=y\n")
        ok(read_stamp(stamp) == {"modver": "1.0", "mod_commit": "abc", "files": "x=y"}, "read_stamp")
        tpl = os.path.join(root, "dist", "Test Mod")
        moddesc = ("[ModManager]\ncmmver=9.2\n\n[ModInfo]\ngame=LE1\nmodname=Test Mod\nmodver=1.0\n\n"
                   "[CUSTOMDLC]\nsourcedirs=DLC_MOD_Test\ndestdirs=DLC_MOD_Test\n\n"
                   "[UPDATES]\nadditionaldeploymentfolders=LICENSE\nadditionaldeploymentfiles=README.txt\n").encode()
        put(os.path.join(tpl, "moddesc.ini"), moddesc)
        put(os.path.join(tpl, "LICENSE", "LICENSE"), b"license")
        put(os.path.join(tpl, "LICENSE", "NOTICE"), b"notice")
        put(os.path.join(tpl, "README.txt"), b"readme")
        put(os.path.join(tpl, "DLC_MOD_Test", "AutoLoad.ini"), b"an older build")
        ok(mod_dlcs(tpl) == ["DLC_MOD_Test"], "mod_dlcs")
        two = os.path.join(root, "two")
        put(os.path.join(two, "moddesc.ini"), b"[CUSTOMDLC]\nsourcedirs=DLC_MOD_A; DLC_MOD_B\n")
        ok(mod_dlcs(two) == ["DLC_MOD_A", "DLC_MOD_B"], "mod_dlcs: two folders")
        le = os.path.join(root, "le")
        ok(le_dir({"MELE_LE_DIR": le}) == le and dlc_dir("DLC_MOD_Test", le) == dlc, "le_dir and dlc_dir")
        ok(wsl_path("E:\\Games\\x y") == "/mnt/e/Games/x y" and wsl_path("C:") == "/mnt/c"
           and wsl_path("/home/x") == "/home/x", "wsl_path")
        try:
            le_dir({"MELE_LE_DIR": os.path.join(root, "nowhere")})
            ok(False, "le_dir refuses a folder without Game/ME1")
        except ArchiveError:
            ok(True, "le_dir refuses a folder without Game/ME1")

        # archive: refuses a moddesc that is not the installed one
        store = os.path.join(root, "store", "before")
        try:
            archive_installed(dlc, tpl, store)
            ok(False, "archive refuses a moddesc md5 that differs from the install record")
        except ArchiveError as e:
            ok("not the one installed" in str(e) and not os.path.exists(store),
               "archive refuses a moddesc md5 that differs from the install record")
        meta_text = open(mt, encoding="utf-8").read().replace("PLACEHOLDER", hashlib.md5(moddesc).hexdigest())
        put(mt, meta_text.encode())
        os.utime(mt, ns=(ns, ns))
        a = archive_installed(dlc, tpl, store)
        key_dir = os.path.join(store, a["key"])
        mod = os.path.join(key_dir, "Test Mod")
        ok(a["key"] == "20261205-" + want[:8] and a["path"] == mod and not a["reused"] and a["dlc_sha256"] == want,
           "archive: key from the UTC install date and the hash")
        ok(all(os.path.isfile(os.path.join(mod, p)) for p in ("moddesc.ini", "LICENSE/LICENSE", "LICENSE/NOTICE",
                                                               "README.txt", "DLC_MOD_Test/AutoLoad.ini"))
           and not os.path.exists(os.path.join(mod, "DLC_MOD_Test", METACMM))
           and os.path.isfile(os.path.join(key_dir, ARCHIVE_JSON)), "archive: a complete mod folder, no _metacmm.txt")
        ok(dlc_files(os.path.join(mod, "DLC_MOD_Test"))["sha256"] == want and compare(dlc, os.path.join(mod, "DLC_MOD_Test")) == [],
           "archive: the DLC copy hashes like the install")
        ok(sorted(os.listdir(store)) == [a["key"]], "archive: no temp folder left")
        again = archive_installed(dlc, tpl, store)
        ok(again["reused"] and again["path"] == mod, "archive: the same build is reused")
        # a damaged archive goes aside and is made again
        put(os.path.join(mod, "DLC_MOD_Test", "AutoLoad.ini"), b"damaged")
        fresh = archive_installed(dlc, tpl, store)
        ok(not fresh["reused"] and len([x for x in os.listdir(store) if ".damaged-" in x]) == 1
           and dlc_files(os.path.join(fresh["path"], "DLC_MOD_Test"))["sha256"] == want,
           "archive: a damaged copy is moved aside, a new one made")
        # a failure part-way leaves no archive and no temp folder
        store2 = os.path.join(root, "store2")
        real = _write_json
        try:
            globals()["_write_json"] = lambda *x: (_ for _ in ()).throw(OSError("injected"))
            archive_installed(dlc, tpl, store2)
            ok(False, "archive: an injected failure raises")
        except OSError:
            ok(os.listdir(store2) == [], "archive: an injected failure leaves nothing behind")
        finally:
            globals()["_write_json"] = real
        # force: a wrong moddesc is archived and recorded as forced
        put(os.path.join(tpl, "moddesc.ini"), moddesc + b"\n; changed\n")
        f = archive_installed(dlc, tpl, os.path.join(root, "store3"), force=True)
        rec = _read_archive(os.path.join(root, "store3", f["key"]))
        ok(rec and rec["forced"] and rec["problems"], "archive --force records why it was forced")
        put(os.path.join(tpl, "moddesc.ini"), moddesc.replace(b"DLC_MOD_Test", b"DLC_MOD_Other"))
        try:
            archive_installed(dlc, tpl, os.path.join(root, "store4"), force=True)
            ok(False, "archive refuses a template of another mod, even forced")
        except ArchiveError:
            ok(True, "archive refuses a template of another mod, even forced")

        # compare
        other = os.path.join(root, "other")
        _copy_tree(dlc, other)
        put(os.path.join(other, "AutoLoad.ini"), b"[Packages]\nmore\n")
        os.remove(os.path.join(other, "a-b.txt"))
        put(os.path.join(other, "new.txt"), b"n")
        put(os.path.join(other, METACMM), b"ignored")
        diff = compare(dlc, other)
        ok(diff == ["AutoLoad.ini has different contents (11 bytes and 16 bytes)", "a-b.txt is only in the first folder",
                    "new.txt is only in the second folder"], "compare names each difference")
    print("e2e_install selftest:", "all passed" if not fails else f"{len(fails)} failed")
    return 1 if fails else 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "--selftest":
            return selftest()
        if cmd == "dlc-files" and len(rest) == 1:
            r = dlc_files(rest[0])
            print(r["sha256"], r["count"])
            return 0
        if cmd == "metacmm" and len(rest) == 1:
            print(json.dumps(read_metacmm(rest[0]), indent=1))
            return 0
        if cmd == "archive" and len(rest) in (3, 4) and (len(rest) == 3 or rest[3] == "--force"):
            print(json.dumps(archive_installed(rest[0], rest[1], rest[2], force=len(rest) == 4), indent=1))
            return 0
        if cmd == "compare" and len(rest) == 2:
            diff = compare(rest[0], rest[1])
            print("\n".join(diff) if diff else "same files")
            return 1 if diff else 0
        if cmd == "le-dir" and not rest:
            print(le_dir())
            return 0
    except (ArchiveError, OSError) as e:
        print(f"e2e_install.py: {e}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
