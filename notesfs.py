"""Symlink-free access to note files (one rule for the web, MCP, writer and indexer).

ACL decisions are made on the *textual* note path ("projects/x.md"). That is only sound if the
textual path is also the canonical one, so every component below NOTES_DIR must be a real
directory / regular file — never a symlink. A symlink anywhere in the path is refused (it could
alias a private folder such as `public/secret.md -> ../finance/secret.md`, or redirect a write
outside the notes directory).

To close the race where a component is swapped for a symlink between the check and the use,
files are not opened by path: each directory is opened relative to its parent with
O_NOFOLLOW | O_DIRECTORY and the file itself with O_NOFOLLOW, all via dir_fd. Writes create the
temp file and rename it inside that same directory descriptor; deletes unlink via dir_fd.

NOTES_DIR itself may be a symlink (e.g. ~/notes -> /data/notes); only what is below it is checked.
"""
import contextlib
import hashlib
import os
import secrets
import stat

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class UnsafePath(ValueError):
    """The path is not a plain relative .md path below the notes root (or crosses a symlink)."""


def split_rel(root, rel):
    """Validate a client path and return its components (no '', '.', '..'; ends in .md)."""
    rel = str(rel or "")
    if os.path.isabs(rel) or not rel.endswith(".md"):
        raise UnsafePath("path must be a relative .md file")
    path = os.path.normpath(os.path.join(root, rel))
    if os.path.commonpath([root, path]) != root or path == root:
        raise UnsafePath("path escapes the notes directory")
    parts = os.path.relpath(path, root).split(os.sep)
    if any(p in ("", ".", "..") for p in parts):
        raise UnsafePath("path escapes the notes directory")
    return parts


def rel_of(root, path):
    """Relative note path for an absolute path below root (or a relative one), validated."""
    rel = os.path.relpath(path, root) if os.path.isabs(path) else path
    return "/".join(split_rel(root, rel))


def _open_dir(root, dirs, create=False):
    """fd of root/dirs... opened without following any symlink below root."""
    fd = os.open(root, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    try:
        for name in dirs:
            try:
                nfd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o755, dir_fd=fd)
                nfd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=fd)
            except OSError as e:          # ELOOP / ENOTDIR: a symlink or a file in the way
                raise UnsafePath("path crosses a symlink or a non-directory") from e
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def check(root, rel):
    """Raise UnsafePath if any existing component of rel is a symlink (or rel is not a file
    path). A missing file / missing directories are fine (they may be created)."""
    parts = split_rel(root, rel)
    try:
        dfd = _open_dir(root, parts[:-1])
    except FileNotFoundError:
        return parts
    try:
        try:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return parts
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePath("note is a symlink or not a regular file")
        return parts
    finally:
        os.close(dfd)


def read_bytes(root, rel):
    """Content of the note, or None if it does not exist. Never follows a symlink."""
    parts = split_rel(root, rel)
    try:
        dfd = _open_dir(root, parts[:-1])
    except FileNotFoundError:
        return None
    try:
        try:
            # O_NONBLOCK: opening a FIFO must not wait for a writer before the regular-file check.
            fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise UnsafePath("note is a symlink") from e
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise UnsafePath("note is not a regular file")
        return f.read()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_atomic(root, rel, content):
    """Atomically replace (or create) the note; temp file and rename stay in one dir fd."""
    parts = split_rel(root, rel)
    dfd = _open_dir(root, parts[:-1], create=True)
    try:
        name = parts[-1]
        tmp = f".haw-{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o644,
                     dir_fd=dfd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            # rename() replaces a symlink entry itself; it never writes through it.
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def remove(root, rel):
    parts = split_rel(root, rel)
    dfd = _open_dir(root, parts[:-1])
    try:
        os.unlink(parts[-1], dir_fd=dfd)
    finally:
        os.close(dfd)


def walk_md(root, skip_dirs=("node_modules",)):
    """Absolute paths of regular .md files below root; symlinked files/dirs are skipped, and
    hidden ones too (same as the former glob('**/*.md'): .git, .obsidian, ...)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith(".")
                             and not os.path.islink(os.path.join(dirpath, d)))
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            if fn.endswith(".md") and not fn.startswith(".") and not os.path.islink(p) and os.path.isfile(p):
                out.append(p)
    return out
