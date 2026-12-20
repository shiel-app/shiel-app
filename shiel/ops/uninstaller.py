"""`shiel uninstall`: work out what Shiel put on this computer, and remove it.

plan() only looks; remove() acts on what plan() returned. Every path is checked before it is listed
and again before it is deleted: it must lie inside the home folder (or %LOCALAPPDATA% on Windows), it
must not be the home folder or one of the shared folders Shiel installs into (~/.config, ~/.local/bin,
~/Library/LaunchAgents, ...), and a symlink is removed as a link, never followed.

Chats, uploads, memories and the accounts database live in <app>/data (and <app>/jobs), not in the
config folder. `--keep-config` therefore keeps those two folders: the app folder is emptied entry by
entry and the data folders stay. Without it, the confirmation names them.

Qwen Code and ComfyUI are removed only when Shiel installed them: setup_apply writes a
`.installed-by-shiel` marker into the folders it creates for them.

Standard library only.
"""
import glob
import os
import shutil
import subprocess
import sys

USER_DATA = ("data", "jobs")   # inside the app folder: chats, uploads, accounts, generated files
MARKER = ".installed-by-shiel"   # setup_apply.INSTALL_MARKER
SEARXNG_CONTAINER = "shiel-searxng"


def write_marker(*dirs):
    """Record that Shiel installed what is in these folders (as setup_apply does)."""
    for d in dirs:
        with open(os.path.join(d, MARKER), "w", encoding="utf-8") as f:
            f.write("Installed by Shiel's setup wizard; `shiel uninstall` removes this folder.\n")


def _norm(p):
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def shiel_root(paths):
    """%LOCALAPPDATA%\\Shiel on Windows (holds app, bin\\shiel.cmd and logs)."""
    return os.path.dirname(paths["logs_dir"])


def allowed_roots(paths, platform):
    roots = [paths["home"]]
    if platform == "win32":
        roots.append(os.path.dirname(shiel_root(paths)))   # %LOCALAPPDATA%
    return [_norm(r) for r in roots]


def protected(paths, platform):
    """Folders that must never be deleted even though they are inside an allowed root."""
    h = paths["home"]
    keep = [h, os.path.dirname(h), os.sep,
            os.path.join(h, ".config"), os.path.join(h, ".local"), os.path.join(h, ".local", "share"),
            os.path.join(h, ".local", "state"), os.path.join(h, ".local", "bin"), os.path.join(h, ".cache"),
            os.path.join(h, "Library"), os.path.join(h, "Library", "Logs"), os.path.join(h, "Library", "Caches"),
            os.path.join(h, "Library", "Application Support"),
            os.path.join(h, "Documents"), os.path.join(h, "Desktop"), os.path.join(h, "Downloads"),
            os.path.join(h, "AppData"), os.path.join(h, "AppData", "Local"), os.path.join(h, "AppData", "Roaming"),
            paths["local_bin"], paths["launch_agents"], paths["systemd_user"],
            os.path.dirname(paths["systemd_user"])]
    if platform == "win32":
        keep += [os.path.dirname(shiel_root(paths)), os.path.join(shiel_root(paths), "bin")]
    out = {_norm(k) for k in keep if k}
    for k in list(out):   # drive roots on Windows ("C:\\")
        out.add(os.path.splitdrive(k)[0] + os.sep)
    return out


def check_path(path, paths, platform):
    """None when `path` may be removed, else the reason it may not."""
    if not path or not os.path.isabs(path):
        return "not an absolute path"
    n = _norm(path)
    if n in protected(paths, platform):
        return "a shared system or home folder"
    if not any(n.startswith(root.rstrip(os.sep) + os.sep) for root in allowed_roots(paths, platform)):
        return "outside your home folder"
    # a real folder must not hold the home folder (e.g. a symlinked parent resolving above it)
    if not os.path.islink(path):
        real = _norm(os.path.realpath(path))
        home = _norm(os.path.realpath(paths["home"]))
        if home == real or home.startswith(real.rstrip(os.sep) + os.sep):
            return "contains your home folder"
    return None


def tree_size(path):
    """Bytes under path, never following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_size
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _docker_has_container(run):
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        r = run([docker, "inspect", "--type", "container", SEARXNG_CONTAINER],
                capture_output=True, text=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return docker if r.returncode == 0 else None


def plan(paths, platform=None, keep_config=False, run=subprocess.run, docker=True):
    """What `shiel uninstall` would remove: (items, refused, kept).

    items:   [{"kind", "path"/"name", "what", "size"}] in removal order
    refused: [(path, reason)] paths that looked like Shiel's but failed check_path
    kept:    [(path, why)] things left in place on purpose
    """
    platform = platform or sys.platform
    items, refused, kept = [], [], []

    def add_path(kind, path, what, need_marker=False, **extra):
        if not path or not (os.path.lexists(path)):
            return
        if need_marker and not (os.path.isdir(path) and not os.path.islink(path)
                                and os.path.isfile(os.path.join(path, MARKER))):
            kept.append((path, "not installed by Shiel"))
            return
        why = check_path(path, paths, platform)
        if why:
            refused.append((path, why))
            return
        items.append({"kind": kind, "path": path, "what": what, "size": tree_size(path), **extra})

    # 1. services
    if platform == "darwin":
        for plist in sorted(glob.glob(os.path.join(paths["launch_agents"], "local.shiel.*.plist"))):
            label = os.path.basename(plist)[:-len(".plist")]
            add_path("launchd", plist, f"launchd agent {label}", label=label)
    elif platform == "win32":
        try:
            has_task = run(["schtasks", "/Query", "/TN", "Shiel"], capture_output=True, text=True,
                           check=False, timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            has_task = False
        if has_task:
            items.append({"kind": "schtask", "name": "Shiel", "what": 'Scheduled task "Shiel" (starts Shiel at sign-in)', "size": 0})
    else:
        for unit in sorted(glob.glob(os.path.join(paths["systemd_user"], "shiel-*"))):
            add_path("systemd", unit, f"systemd user unit {os.path.basename(unit)}", unit=os.path.basename(unit))

    # 2. the SearXNG container the wizard started
    if docker:
        d = _docker_has_container(run)
        if d:
            items.append({"kind": "docker", "name": SEARXNG_CONTAINER, "docker": d,
                          "what": f"Docker container {SEARXNG_CONTAINER} (web search)", "size": 0})

    # 3. the `shiel` command, logs
    if platform == "win32":
        add_path("file", os.path.join(shiel_root(paths), "bin", "shiel.cmd"), "The shiel command")
    else:
        add_path("file", os.path.join(paths["local_bin"], "shiel"), "The shiel command")
    logs = paths["logs_dir"]
    if platform not in ("darwin", "win32") and os.path.basename(logs) == "logs" \
            and os.path.basename(os.path.dirname(logs)) == "shiel":
        logs = os.path.dirname(logs)   # ~/.local/state/shiel
    add_path("dir", logs, "Logs")

    # 4. Qwen Code and ComfyUI, when Shiel installed them
    add_path("dir", paths.get("qwen_prefix"), "Qwen Code (installed by Shiel)", need_marker=True)
    add_path("dir", paths.get("qwen_home"), "Qwen Code settings (created by Shiel)", need_marker=True)
    add_path("dir", paths.get("comfy_dir"), "ComfyUI (installed by Shiel)", need_marker=True)
    shared = paths.get("comfy_shared")
    if shared and os.path.isdir(shared):
        kept.append((shared, f"shared image models ({human(tree_size(shared))}); delete it yourself if nothing else uses it"))

    # 5. settings, accounts and keys
    if keep_config:
        if os.path.isdir(paths["config_dir"]):
            kept.append((paths["config_dir"], "--keep-config"))
    else:
        add_path("dir", paths["config_dir"], "Settings and API keys", warn=True)

    # 6. the app itself (last: this command runs from it)
    app = paths["app_dir"]
    if os.path.isdir(app) and not (os.path.isfile(os.path.join(app, "server.py"))
                                   or os.path.isfile(os.path.join(app, "shielctl.py"))):
        refused.append((app, "doesn't look like a Shiel folder"))
    else:
        note = " (a git checkout: local changes go too)" if os.path.isdir(os.path.join(app, ".git")) else ""
        held = [d for d in USER_DATA if os.path.lexists(os.path.join(app, d))]
        if keep_config and held and os.path.isdir(app) and not os.path.islink(app):
            # keep chats and uploads: remove everything in the app folder except the data folders
            for entry in sorted(os.listdir(app)):
                if entry in USER_DATA:
                    continue
                add_path("dir" if os.path.isdir(os.path.join(app, entry)) and not os.path.islink(os.path.join(app, entry))
                         else "file", os.path.join(app, entry),
                         "Shiel app file or folder" + note, app=True)
            for d in held:
                kept.append((os.path.join(app, d), "--keep-config keeps your chats, uploads and accounts"))
        elif held:
            names = ", ".join(os.path.join(app, d) for d in held)
            add_path("dir", app, "Shiel app, its Python environment and downloaded models" + note, app=True,
                     warn=f"This also deletes your chats, uploads and accounts ({names}). Use --keep-config to keep them.")
        else:
            add_path("dir", app, "Shiel app, its Python environment and downloaded models" + note, app=True)
        parent, name = os.path.dirname(app.rstrip(os.sep)), os.path.basename(app.rstrip(os.sep))
        for suffix in (".bootstrap.status", ".bootstrap.log", ".bootstrap.lock"):
            add_path("file", os.path.join(parent, f".{name}{suffix}"), "Installer status file")
    if platform == "win32":
        kept.append((os.path.join(shiel_root(paths), "bin"), "uv and the PATH entry the installer added"))
    return items, refused, kept


def describe(items, refused, kept, out=print):
    total = 0
    out("Shiel uninstall will remove:")
    for it in items:
        size = it.get("size") or 0
        total += size
        where = it.get("path") or it.get("name")
        out(f"  - {it['what']}: {where}" + (f"  [{human(size)}]" if size >= 1024 * 1024 else ""))
        if it.get("warn"):
            out("      ! " + (it["warn"] if isinstance(it["warn"], str)
                              else "This holds your API keys and sign-in settings. Use --keep-config to keep it."))
    if not items:
        out("  (nothing found)")
    out(f"Total: {human(total)}")
    for path, why in kept:
        out(f"Keeping {path}: {why}")
    for path, why in refused:
        out(f"Not removing {path}: {why}. Delete it yourself if you want it gone.")


def _rm(path, paths, platform):
    why = check_path(path, paths, platform)
    if why:
        raise RuntimeError(f"refusing to remove {path}: {why}")
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path)


def _defer_windows_delete(paths_to_delete, popen=subprocess.Popen):
    """cmd.exe can't delete the folder Python and shiel.cmd are running from; do it once we've exited."""
    parts = ["ping -n 4 127.0.0.1 >nul"]
    for p in paths_to_delete:
        parts.append(f'rmdir /s /q "{p}"' if os.path.isdir(p) else f'del /f /q "{p}"')
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen(["cmd", "/c", " & ".join(parts)], creationflags=flags, close_fds=True)


def remove(items, paths, platform=None, run=subprocess.run, out=print, popen=subprocess.Popen):
    """Remove what plan() listed. Returns the number of failures."""
    platform = platform or sys.platform
    failures = 0
    reload_systemd = False
    deferred = []
    for it in items:
        kind = it["kind"]
        try:
            if kind == "launchd":
                uid = os.getuid()
                run(["launchctl", "bootout", f"gui/{uid}/{it['label']}"], capture_output=True, check=False)
                _rm(it["path"], paths, platform)
            elif kind == "systemd":
                if it["unit"].endswith((".service", ".timer", ".socket")):
                    run(["systemctl", "--user", "disable", "--now", it["unit"]], capture_output=True, check=False)
                _rm(it["path"], paths, platform)
                reload_systemd = True
            elif kind == "schtask":
                r = run(["schtasks", "/Delete", "/F", "/TN", it["name"]], capture_output=True, text=True, check=False)
                if r.returncode != 0:
                    out(f"  (no scheduled task {it['name']} to remove)")
                    continue
            elif kind == "docker":
                run([it["docker"], "rm", "-f", it["name"]], capture_output=True, check=False)
            elif platform == "win32" and (it.get("app") or it["path"].lower().endswith("shiel.cmd")):
                deferred.append(it["path"])
                continue
            else:
                _rm(it["path"], paths, platform)
            out(f"  removed {it.get('path') or it.get('name')}")
        except Exception as e:   # keep going: remove as much as we can, then report
            failures += 1
            out(f"  could not remove {it.get('path') or it.get('name')}: {e}")
    if reload_systemd:
        run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
    if deferred:
        for p in deferred:
            why = check_path(p, paths, platform)
            if why:
                failures += 1
                out(f"  could not remove {p}: {why}")
        ok = [p for p in deferred if not check_path(p, paths, platform)]
        if ok:
            _defer_windows_delete(ok, popen=popen)
            for p in ok:
                out(f"  {p} will be removed a few seconds after this window closes")
    return failures
