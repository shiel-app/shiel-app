"""Copies of the files a Rewind (or Edit message) is about to overwrite or delete.

Rewind puts files back as they were before a message, so whatever the user typed into them since would be
gone. Before the agent's own rewind runs, every file it could touch is copied here; afterwards the copies of
files that didn't change are dropped, so what is left is exactly what was replaced or deleted.

On disk (never inside a project; a ".gitignore" of "*" at the top keeps a home folder that is a git
repository from picking them up):

  <root>/<project name> (<first 12 characters of the session id>)/<YYYY-MM-DD HHMMSS>/
      <path inside the project>            (files outside it go under "outside-the-project/")
      _shiel-copies.txt                    one original path per line

root is ~/Shiel Rewind Copies, or webui.json's "code_rewind_copies" (SHIEL_REWIND_COPIES overrides both).
Bounds: one rewind copies at most MAX_ONE bytes (more refuses the rewind of files); copies older than
MAX_AGE_DAYS, and the oldest ones once all of them pass MAX_TOTAL bytes, are removed after each save. Only
folders this module made (the name pattern and the list file) are ever removed.
"""
import filecmp
import os
import re
import shutil
import time

MAX_ONE = 200 * 1024 * 1024
MAX_TOTAL = 500 * 1024 * 1024
MAX_AGE_DAYS = 30
LIST = "_shiel-copies.txt"
_SESSION = re.compile(r".* \([\w-]{1,12}\)")
_STAMP = re.compile(r"\d{4}-\d\d-\d\d \d{6}(-\d+)?")


class CopyError(RuntimeError):
    """The files couldn't be copied, so they must not be changed; the message is for the user."""


def root_dir(cfg=None):
    p = os.environ.get("SHIEL_REWIND_COPIES") or (cfg or {}).get("code_rewind_copies") or "~/Shiel Rewind Copies"
    return os.path.abspath(os.path.expanduser(str(p)))


def shown(path):
    """path as a person reads it: under the home folder it starts with "~"."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


class Copies:
    def __init__(self, root, folder, pairs):
        self.root, self.folder, self.pairs = root, folder, pairs   # pairs: [(original, copy)]

    def finish(self):
        """Drops the copies of files that are still the same. Returns (folder or None, how many are kept)."""
        kept = []
        for src, dst in self.pairs:
            try:
                if os.path.isfile(src) and filecmp.cmp(src, dst, shallow=False):
                    os.remove(dst)
                    continue
            except OSError:
                pass      # can't tell: keep it
            kept.append(src)
        if not kept:
            shutil.rmtree(self.folder, ignore_errors=True)
            try:
                os.rmdir(os.path.dirname(self.folder))
            except OSError:
                pass
            return None, 0
        _write_list(self.folder, kept)
        for top, dirs, names in os.walk(self.folder, topdown=False):
            if top != self.folder and not os.listdir(top):
                os.rmdir(top)
        return self.folder, len(kept)


def _write_list(folder, paths):
    with open(os.path.join(folder, LIST), "w", encoding="utf-8") as f:
        f.write("".join(p + "\n" for p in paths))


def save(root, sid, base, paths, now=None):
    """Copies the files among paths (absolute, or relative to base) that exist. Returns Copies, or None when
    there is nothing to copy. Raises CopyError, having changed nothing outside root, when it can't."""
    base = os.path.realpath(base)
    files, seen, total = [], set(), 0
    for p in paths:
        if not isinstance(p, str) or not p or "\0" in p:
            continue
        real = os.path.realpath(os.path.join(base, os.path.expanduser(p)))
        if real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        try:
            total += os.path.getsize(real)
        except OSError:
            pass
        files.append(real)
    if not files:
        return None
    if total > MAX_ONE:
        raise CopyError(f"The files to put back are over {MAX_ONE // (1024 * 1024)} MB, too large to save copies "
                        "of first, so nothing was changed. Choose Conversation only.")
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "-", os.path.basename(base)).strip(" .")[:60] or "project"
    session = os.path.join(root, f"{name} ({re.sub(r'[^A-Za-z0-9_-]', '', str(sid))[:12]})")
    stamp = time.strftime("%Y-%m-%d %H%M%S", time.localtime(now))
    folder = None
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        ignore = os.path.join(root, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as f:
                f.write("*\n")
        os.makedirs(session, mode=0o700, exist_ok=True)
        for i in range(100):
            try:
                os.mkdir(os.path.join(session, stamp + (f"-{i}" if i else "")), 0o700)
            except FileExistsError:
                continue
            folder = os.path.join(session, stamp + (f"-{i}" if i else ""))
            break
        if folder is None:
            raise OSError("no free folder name")
        _write_list(folder, files)
        pairs = []
        for src in files:
            inside = src.startswith(base.rstrip(os.sep) + os.sep)
            rel = os.path.relpath(src, base) if inside else \
                os.path.join("outside-the-project", os.path.splitdrive(src)[1].lstrip("\\/"))
            dst = os.path.join(folder, rel)
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
            shutil.copy2(src, dst)
            pairs.append((src, dst))
    except OSError as e:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        raise CopyError(f"Couldn't save copies of the files first ({e.strerror or e}), so nothing was changed. "
                        "Choose Conversation only.") from None
    prune(root, keep=folder, now=now)
    return Copies(root, folder, pairs)


def _ours(root):
    """[(modified, folder, bytes)] of the copy folders under root."""
    out = []
    try:
        sessions = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and _SESSION.fullmatch(e.name)]
        for s in sessions:
            for e in os.scandir(s.path):
                if not (e.is_dir(follow_symlinks=False) and _STAMP.fullmatch(e.name)
                        and os.path.isfile(os.path.join(e.path, LIST))):
                    continue
                size = 0
                for top, _, names in os.walk(e.path):
                    size += sum(os.lstat(os.path.join(top, n)).st_size for n in names)
                out.append((e.stat().st_mtime, e.path, size))
    except OSError:
        pass
    return out


def prune(root, keep=None, now=None):
    now = time.time() if now is None else now
    total = 0
    for when, folder, size in sorted(_ours(root), reverse=True):   # newest first
        total += size
        if folder != keep and (now - when > MAX_AGE_DAYS * 86400 or total > MAX_TOTAL):
            shutil.rmtree(folder, ignore_errors=True)
            try:
                os.rmdir(os.path.dirname(folder))
            except OSError:
                pass


def purge(root, sids):
    """Removes every copy made for these sessions (an account's data being erased)."""
    tails = {f" ({re.sub(r'[^A-Za-z0-9_-]', '', str(s))[:12]})" for s in sids}
    try:
        for e in os.scandir(root):
            if e.is_dir(follow_symlinks=False) and any(e.name.endswith(t) for t in tails):
                shutil.rmtree(e.path, ignore_errors=True)
    except OSError:
        pass
