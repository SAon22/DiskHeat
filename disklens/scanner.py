"""DiskLens scanning core: traversal, size aggregation and analysis.

Strictly read-only. It lists directories and reads metadata; duplicate
detection additionally *reads* file contents. Nothing is ever written to,
moved or deleted from the scanned tree.
"""
import csv
import ctypes
import hashlib
import heapq
import os
import stat
import sys
import threading
import time
from array import array
from operator import itemgetter

IS_WINDOWS = os.name == 'nt'

ATTR_SPARSE = 0x200
ATTR_REPARSE = 0x400
ATTR_COMPRESSED = 0x800
ATTR_OFFLINE = 0x1000
ATTR_RECALL_ON_OPEN = 0x40000
ATTR_RECALL_ON_DATA_ACCESS = 0x400000
# Cloud placeholders (OneDrive etc.): content is not on the local disk.
NOT_LOCAL = ATTR_OFFLINE | ATTR_RECALL_ON_OPEN | ATTR_RECALL_ON_DATA_ACCESS
# Files whose allocation can't be derived from the logical size.
NEEDS_REAL_ALLOC = ATTR_SPARSE | ATTR_COMPRESSED | NOT_LOCAL
# Reparse tags with this bit (symlinks, junctions, mount points) point elsewhere.
NAME_SURROGATE = 0x20000000
MAX_ERRORS_KEPT = 5000

if IS_WINDOWS:
    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _k32.GetCompressedFileSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
    _k32.GetCompressedFileSizeW.restype = ctypes.c_ulong


def to_os_path(path):
    """Absolute path with the \\\\?\\ prefix so paths longer than 260 chars work."""
    path = os.path.abspath(path)
    if not IS_WINDOWS or path.startswith('\\\\?\\'):
        return path
    if path.startswith('\\\\'):
        return '\\\\?\\UNC\\' + path[2:]
    return '\\\\?\\' + path


def display_path(path):
    if path.startswith('\\\\?\\UNC\\'):
        return '\\\\' + path[8:]
    if path.startswith('\\\\?\\'):
        return path[4:]
    return path


def cluster_size(path):
    """Allocation unit of the volume containing `path` (falls back to 4 KiB)."""
    if not IS_WINDOWS:
        return os.statvfs(path).f_frsize or 4096
    buf = ctypes.create_unicode_buffer(1024)
    if not _k32.GetVolumePathNameW(ctypes.c_wchar_p(path), buf, 1024):
        return 4096
    spc, bps, free, total = (ctypes.c_ulong() for _ in range(4))
    ok = _k32.GetDiskFreeSpaceW(buf.value, ctypes.byref(spc), ctypes.byref(bps),
                                ctypes.byref(free), ctypes.byref(total))
    return (spc.value * bps.value) if ok and spc.value * bps.value else 4096


def real_allocated(path, fallback):
    """On-disk size for compressed / sparse / cloud files (metadata only, no hydration)."""
    if not IS_WINDOWS:
        return fallback
    high = ctypes.c_ulong(0)
    low = _k32.GetCompressedFileSizeW(path, ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error() != 0:
        return fallback
    return (high.value << 32) | low


def ext_of(name):
    i = name.rfind('.')
    return name[i:].lower() if i > 0 else ''


class DirNode:
    """A scanned directory. Files are kept in parallel compact arrays to save memory."""
    __slots__ = ('name', 'parent', 'dirs', 'names', 'sizes', 'allocs',
                 'size', 'alloc', 'file_count', 'dir_count', 'error', 'cat')

    def __init__(self, name, parent=None):
        self.name = name            # root node: full display path
        self.parent = parent
        self.dirs = []
        self.names = []
        self.sizes = array('q')     # logical sizes
        self.allocs = array('q')    # allocated (on-disk) sizes
        self.size = self.alloc = 0  # aggregated totals (set by aggregate())
        self.file_count = self.dir_count = 0
        self.error = None           # message if the directory couldn't be fully listed
        self.cat = -1               # dominant file category (set by the treemap view)

    def path(self):
        parts = []
        node = self
        while node.parent is not None:
            parts.append(node.name)
            node = node.parent
        return os.path.join(node.name, *reversed(parts))

    def file_path(self, i):
        return os.path.join(self.path(), self.names[i])

    def __repr__(self):
        return f'DirNode({self.name!r}, size={self.size}, alloc={self.alloc})'


class Scanner:
    """Scans one directory tree. Run `run()` in a worker thread; read counters from any thread."""

    def __init__(self, root_path):
        self.root_path = os.path.abspath(root_path)
        self.cancel_event = threading.Event()
        self.file_count = self.dir_count = self.link_count = self.error_count = 0
        self.bytes = self.alloc_bytes = 0
        self.errors = []            # (display path, message), capped
        self.current = ''
        self.started = self.finished = None
        self.cluster = 4096
        self._lock = threading.Lock()   # guards counters across scan threads

    def cancel(self):
        self.cancel_event.set()

    @property
    def cancelled(self):
        return self.cancel_event.is_set()

    def elapsed(self):
        if self.started is None:
            return 0.0
        return (self.finished or time.perf_counter()) - self.started

    def _error(self, node, path, exc):
        msg = getattr(exc, 'strerror', None) or str(exc)
        if node is not None and node.error is None:
            node.error = msg
        with self._lock:
            self.error_count += 1
            if len(self.errors) < MAX_ERRORS_KEPT:
                self.errors.append((display_path(path), msg))

    def _list_dir(self, node, path):
        """List one directory into `node`. Returns [(child, path)] to scan next."""
        try:
            it = os.scandir(path)
        except OSError as e:            # permission denied, vanished, ...
            self._error(node, path, e)
            return []
        cluster = self.cluster
        cancelled = self.cancel_event.is_set
        names, sizes, allocs = node.names, node.sizes, node.allocs
        todo = []
        nbytes = nalloc = links = 0
        with it:
            while not cancelled():      # checked per entry: huge folders stop promptly
                try:
                    entry = next(it)
                except StopIteration:
                    break
                except OSError as e:
                    self._error(node, path, e)
                    break
                try:
                    # Cached from the directory listing on Windows: no extra syscall.
                    st = entry.stat(follow_symlinks=False)
                except OSError as e:     # entry disappeared (non-Windows)
                    self._error(node, entry.path, e)
                    continue
                attrs = getattr(st, 'st_file_attributes', 0)
                if (stat.S_ISLNK(st.st_mode) or
                        (attrs & ATTR_REPARSE and getattr(st, 'st_reparse_tag', 0) & NAME_SURROGATE)):
                    links += 1           # symlink / junction / mount point: never followed
                    continue
                if stat.S_ISDIR(st.st_mode):
                    child = DirNode(entry.name, node)
                    node.dirs.append(child)
                    todo.append((child, entry.path))
                else:
                    size = st.st_size
                    alloc = -(-size // cluster) * cluster
                    if attrs & NEEDS_REAL_ALLOC:
                        alloc = real_allocated(entry.path, alloc)
                    names.append(entry.name)
                    sizes.append(size)
                    allocs.append(alloc)
                    nbytes += size
                    nalloc += alloc
        with self._lock:
            self.dir_count += 1
            self.file_count += len(names)
            self.bytes += nbytes
            self.alloc_bytes += nalloc
            self.link_count += links
        return todo

    def run(self, workers=6):
        """Scan the tree and return the aggregated root DirNode.

        Directory listing is I/O bound and releases the GIL, so several threads
        list directories concurrently. Each directory is filled by exactly one
        thread. Links/junctions are never followed, so traversal cannot leave
        the selected tree or loop.
        """
        self.started = time.perf_counter()
        if not os.path.isdir(self.root_path):
            raise NotADirectoryError(f'Not a directory: {self.root_path}')
        self.cluster = cluster_size(self.root_path)
        root = DirNode(self.root_path)
        stack = [(root, to_os_path(self.root_path))]
        cond = threading.Condition(self._lock)
        busy = [0]
        cancel = self.cancel_event

        def worker():
            while True:
                with cond:
                    while not stack and busy[0] and not cancel.is_set():
                        cond.wait(0.1)
                    if cancel.is_set() or not stack:
                        cond.notify_all()
                        return
                    node, path = stack.pop()
                    busy[0] += 1
                self.current = path
                try:
                    todo = self._list_dir(node, path)
                except Exception as e:   # never let one directory kill the scan
                    self._error(node, path, e)
                    todo = []
                with cond:
                    stack.extend(todo)
                    busy[0] -= 1
                    cond.notify_all()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, workers))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        aggregate(root)
        self.finished = time.perf_counter()
        return root


def scan(path):
    return Scanner(path).run()


def walk(root):
    """Yield every DirNode (pre-order)."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.dirs)


def aggregate(root):
    """Compute recursive size/alloc/file_count/dir_count bottom-up (no recursion)."""
    for node in reversed(list(walk(root))):
        size, alloc = sum(node.sizes), sum(node.allocs)
        files, dirs = len(node.names), len(node.dirs)
        for d in node.dirs:
            size += d.size
            alloc += d.alloc
            files += d.file_count
            dirs += d.dir_count
        node.size, node.alloc, node.file_count, node.dir_count = size, alloc, files, dirs
    return root


def largest_files(root, n=1000, key='alloc'):
    """Top-n files as (size, alloc, node, index), largest first."""
    gen = ((s, a, node, i) for node in walk(root)
           for i, (s, a) in enumerate(zip(node.sizes, node.allocs)))
    return heapq.nlargest(n, gen, key=itemgetter(1 if key == 'alloc' else 0))


def extension_stats(root):
    """[(ext, count, size, alloc)] sorted by allocated size, largest first."""
    stats = {}
    for node in walk(root):
        for name, s, a in zip(node.names, node.sizes, node.allocs):
            rec = stats.get(ext := ext_of(name))
            if rec is None:
                stats[ext] = [1, s, a]
            else:
                rec[0] += 1
                rec[1] += s
                rec[2] += a
    return sorted(((e, *v) for e, v in stats.items()), key=itemgetter(3), reverse=True)


def _hash_file(path, limit=None):
    h = hashlib.blake2b(digest_size=20)
    remaining = limit
    with open(path, 'rb') as f:     # read-only
        while remaining is None or remaining > 0:
            chunk = f.read(1 << 20 if remaining is None else min(1 << 20, remaining))
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return h.digest()


def _is_local(path):
    try:
        return not (getattr(os.lstat(path), 'st_file_attributes', 0) & NOT_LOCAL)
    except OSError:
        return False


def find_duplicates(root, min_size=1, cancel_event=None, progress=None):
    """Groups of identical files: [(size, [display paths])], most wasted space first.

    Size match -> hash of first 64 KiB -> full content hash. Cloud placeholder
    files are skipped so that reading never triggers a download.
    """
    by_size = {}
    for node in walk(root):
        for i, s in enumerate(node.sizes):
            if s >= min_size:
                by_size.setdefault(s, []).append((node, i))
    candidates = sorted(((s, v) for s, v in by_size.items() if len(v) > 1), reverse=True)
    total = sum(len(v) for _, v in candidates)
    done = 0
    head = 64 * 1024
    groups = []
    for size, items in candidates:
        buckets = {}
        for node, i in items:
            if cancel_event is not None and cancel_event.is_set():
                return sorted(groups, key=lambda g: g[0] * (len(g[1]) - 1), reverse=True)
            done += 1
            if progress and done % 50 == 0:
                progress(done, total)
            path = to_os_path(node.file_path(i))
            if not _is_local(path):
                continue
            try:
                buckets.setdefault(_hash_file(path, head), []).append(path)
            except OSError:
                continue
        for paths in buckets.values():
            if len(paths) < 2:
                continue
            if size <= head:
                full = {b'': paths}
            else:
                full = {}
                for p in paths:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    try:
                        full.setdefault(_hash_file(p), []).append(p)
                    except OSError:
                        continue
            for same in full.values():
                if len(same) > 1:
                    groups.append((size, sorted(display_path(p) for p in same)))
    if progress:
        progress(total, total)
    return sorted(groups, key=lambda g: g[0] * (len(g[1]) - 1), reverse=True)


def write_csv(root, out_path):
    """Write every directory and file with logical and allocated sizes."""
    with open(out_path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['type', 'path', 'logical_size', 'allocated_size', 'files', 'folders'])
        for node in walk(root):
            base = node.path()
            w.writerow(['dir', base, node.size, node.alloc, node.file_count, node.dir_count])
            for name, s, a in zip(node.names, node.sizes, node.allocs):
                w.writerow(['file', os.path.join(base, name), s, a, 1, 0])


if __name__ == '__main__':
    # Headless benchmark: python -m disklens.scanner <path> [--mem]
    import tracemalloc
    target = sys.argv[1] if len(sys.argv) > 1 else '.'
    if '--mem' in sys.argv:
        tracemalloc.start()   # accurate peak, but slows the scan ~2x
    sc = Scanner(target)
    tree = sc.run()
    peak = tracemalloc.get_traced_memory()[1] if tracemalloc.is_tracing() else 0
    t = sc.elapsed()
    print(f'{target}: {sc.file_count:,} files, {sc.dir_count:,} folders, '
          f'logical {tree.size / 2**30:.2f} GiB, allocated {tree.alloc / 2**30:.2f} GiB')
    print(f'{t:.2f} s, {sc.file_count / t:,.0f} files/s, errors {sc.error_count}, '
          f'links skipped {sc.link_count}' + (f', peak traced memory {peak / 2**20:.1f} MiB' if peak else ''))
