import csv
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from disklens import scanner
from disklens.scanner import Scanner, scan
from disklens import treemap
from disklens.treemap import squarify


def write(path, size, byte=b'x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(byte * size)


def make_junction(link, target):
    r = subprocess.run(['cmd', '/c', 'mklink', '/J', link, target], capture_output=True)
    return r.returncode == 0


def find(root, *names):
    node = root
    for n in names:
        node = next(d for d in node.dirs if d.name == n)
    return node


def snapshot(root):
    """(relative path, size, mtime_ns) of everything under root."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            st = os.lstat(p)
            out.append((os.path.relpath(p, root), st.st_size, st.st_mtime_ns))
    return sorted(out)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='disklens_test_')
        self.root = os.path.join(self.tmp, 'root')
        write(os.path.join(self.root, 'a.txt'), 100)
        write(os.path.join(self.root, 'b.bin'), 5000)
        write(os.path.join(self.root, 'sub', 'c.txt'), 2000)
        write(os.path.join(self.root, 'sub', 'deep', 'd.TXT'), 10000)
        write(os.path.join(self.root, 'sub', 'deep', 'empty.dat'), 0)
        os.makedirs(os.path.join(self.root, 'emptydir'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_aggregates_sizes_and_counts(self):
        sc = Scanner(self.root)
        root = sc.run()
        self.assertEqual(root.size, 17100)
        self.assertEqual(root.file_count, 5)
        self.assertEqual(root.dir_count, 3)            # sub, sub/deep, emptydir
        self.assertEqual(find(root, 'sub').size, 12000)
        self.assertEqual(find(root, 'sub').file_count, 3)
        self.assertEqual(find(root, 'sub', 'deep').size, 10000)
        self.assertEqual(find(root, 'emptydir').size, 0)
        self.assertEqual((sc.file_count, sc.bytes, sc.dir_count), (5, 17100, 4))
        self.assertEqual(sc.error_count, 0)
        self.assertFalse(sc.cancelled)

    def test_allocated_size_rounds_to_clusters(self):
        sc = Scanner(self.root)
        root = sc.run()
        c = sc.cluster
        self.assertGreater(c, 0)
        deep = find(root, 'sub', 'deep')
        by_name = dict(zip(deep.names, deep.allocs))
        self.assertEqual(by_name['empty.dat'], 0)
        self.assertEqual(by_name['d.TXT'] % c, 0)
        self.assertGreaterEqual(by_name['d.TXT'], 10000)
        # Allocated total is the sum of the per-file allocations.
        self.assertEqual(root.alloc, sum(a for n in scanner.walk(root) for a in n.allocs))
        self.assertGreaterEqual(root.alloc, root.size)

    def test_junction_cycle_not_followed(self):
        link = os.path.join(self.root, 'sub', 'loop')
        if not make_junction(link, self.root):
            self.skipTest('cannot create junction')
        sc = Scanner(self.root)
        root = sc.run()
        self.assertEqual(sc.link_count, 1)
        self.assertEqual(root.size, 17100)       # nothing counted twice
        self.assertNotIn('loop', [d.name for d in find(root, 'sub').dirs])

    def test_junction_outside_root_not_traversed(self):
        outside = os.path.join(self.tmp, 'outside')
        write(os.path.join(outside, 'big.bin'), 50000)
        if not make_junction(os.path.join(self.root, 'out'), outside):
            self.skipTest('cannot create junction')
        root = scan(self.root)
        self.assertEqual(root.size, 17100)

    def test_symlinks_not_followed(self):
        try:
            os.symlink(self.root, os.path.join(self.root, 'dirlink'), target_is_directory=True)
            os.symlink(os.path.join(self.root, 'b.bin'), os.path.join(self.root, 'filelink'))
        except OSError:
            self.skipTest('symlink creation not permitted (needs Developer Mode)')
        sc = Scanner(self.root)
        root = sc.run()
        self.assertEqual(sc.link_count, 2)
        self.assertEqual(root.size, 17100)

    def test_permission_error_is_recorded_and_scan_continues(self):
        real = os.scandir
        def fake(path):
            if path.endswith('sub'):
                raise PermissionError(5, 'Access is denied', path)
            return real(path)
        with mock.patch('disklens.scanner.os.scandir', fake):
            sc = Scanner(self.root)
            root = sc.run()
        self.assertEqual(sc.error_count, 1)
        self.assertTrue(sc.errors[0][0].endswith('sub'))
        self.assertFalse(sc.errors[0][0].startswith('\\\\?\\'))
        self.assertEqual(find(root, 'sub').error, 'Access is denied')
        self.assertEqual(root.size, 5100)        # rest of the tree still counted

    def test_disappearing_directory(self):
        real = os.scandir
        def fake(path):
            if path.endswith('deep'):
                for n in os.listdir(path):        # vanishes between listing and scanning
                    os.remove(os.path.join(path, n))
                os.rmdir(path)
            return real(path)
        with mock.patch('disklens.scanner.os.scandir', fake):
            sc = Scanner(self.root)
            root = sc.run()
        self.assertEqual(sc.error_count, 1)
        self.assertEqual(root.size, 7100)

    def test_cancel_returns_partial_result(self):
        real = os.scandir
        sc = Scanner(self.root)
        def fake(path):
            if os.path.basename(path) != 'root':
                sc.cancel()                       # cancel once the root has been listed
            return real(path)
        with mock.patch('disklens.scanner.os.scandir', fake):
            root = sc.run(workers=1)
        self.assertTrue(sc.cancelled)
        self.assertLessEqual(sc.dir_count, 2)     # root + the folder that was interrupted
        self.assertEqual(root.size, 5100)         # nothing listed after cancel

    def test_long_paths(self):
        deep = scanner.to_os_path(self.root)
        for _ in range(12):
            deep = os.path.join(deep, 'x' * 30)
        write(os.path.join(deep, 'long.bin'), 123)
        self.assertGreater(len(deep), 300)
        sc = Scanner(self.root)
        root = sc.run()
        self.assertEqual(sc.error_count, 0)
        self.assertEqual(root.size, 17100 + 123)

    def test_not_a_directory(self):
        with self.assertRaises(NotADirectoryError):
            scan(os.path.join(self.root, 'a.txt'))

    def test_largest_files_and_extensions(self):
        root = scan(self.root)
        top = scanner.largest_files(root, n=2, key='size')
        self.assertEqual([(t[2].names[t[3]], t[0]) for t in top], [('d.TXT', 10000), ('b.bin', 5000)])
        self.assertTrue(top[0][2].file_path(top[0][3]).endswith(os.path.join('deep', 'd.TXT')))
        exts = {e: (cnt, size) for e, cnt, size, _ in scanner.extension_stats(root)}
        self.assertEqual(exts['.txt'], (3, 12100))     # case-insensitive
        self.assertEqual(exts['.bin'], (1, 5000))
        self.assertEqual(scanner.ext_of('.gitignore'), '')
        self.assertEqual(scanner.ext_of('noext'), '')

    def test_duplicates(self):
        write(os.path.join(self.root, 'dup1.bin'), 200000, b'q')
        write(os.path.join(self.root, 'sub', 'dup2.bin'), 200000, b'q')
        # Same size and same first 64 KiB, different tail -> not a duplicate.
        with open(os.path.join(self.root, 'near.bin'), 'wb') as f:
            f.write(b'q' * 199999 + b'z')
        write(os.path.join(self.root, 'small1'), 10, b'k')
        write(os.path.join(self.root, 'small2'), 10, b'k')
        before = snapshot(self.root)
        root = scan(self.root)
        groups = scanner.find_duplicates(root, min_size=1)
        self.assertEqual(snapshot(self.root), before)     # read-only
        sizes = sorted((s, len(p)) for s, p in groups)
        self.assertEqual(sizes, [(10, 2), (200000, 2)])
        big = next(p for s, p in groups if s == 200000)
        self.assertTrue(any(p.endswith('dup1.bin') for p in big))
        self.assertFalse(any(p.endswith('near.bin') for p in big))
        self.assertEqual(len(scanner.find_duplicates(root, min_size=100)), 1)

    def test_csv_export(self):
        root = scan(self.root)
        out = os.path.join(self.tmp, 'report.csv')
        scanner.write_csv(root, out)
        with open(out, encoding='utf-8-sig') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(sum(r['type'] == 'file' for r in rows), 5)
        self.assertEqual(sum(r['type'] == 'dir' for r in rows), 4)
        self.assertEqual(int(rows[0]['logical_size']), 17100)

    def test_scan_is_read_only(self):
        before = snapshot(self.root)
        scan(self.root)
        self.assertEqual(snapshot(self.root), before)


class TreemapTests(unittest.TestCase):
    def test_areas_proportional_and_inside(self):
        vals = [500, 300, 120, 50, 20, 7, 2, 1]
        rects = squarify(vals, 10, 20, 400, 300)
        self.assertEqual(len(rects), len(vals))
        total_area = 400 * 300
        for v, (x, y, w, h) in zip(vals, rects):
            self.assertAlmostEqual(w * h, v / sum(vals) * total_area, places=6)
            self.assertGreaterEqual(x, 10 - 1e-9)
            self.assertGreaterEqual(y, 20 - 1e-9)
            self.assertLessEqual(x + w, 410 + 1e-6)
            self.assertLessEqual(y + h, 320 + 1e-6)

    def test_no_overlap(self):
        rects = squarify([9, 7, 6, 5, 3, 2, 2, 1], 0, 0, 120, 80)
        for i, a in enumerate(rects):
            for b in rects[i + 1:]:
                ox = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
                oy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
                self.assertFalse(ox > 1e-6 and oy > 1e-6, (a, b))

    def test_unsorted_tail_has_no_slivers(self):
        # A large "Others" value placed last must not produce extreme aspect ratios.
        vals = [400, 300, 200] + [12] * 30 + [900]
        rects = squarify(vals, 0, 0, 600, 400)
        worst = max(max(w / h, h / w) for _, _, w, h in rects)
        self.assertLess(worst, 8)
        self.assertAlmostEqual(sum(w * h for _, _, w, h in rects), 600 * 400, places=6)

    def test_degenerate(self):
        self.assertEqual(squarify([], 0, 0, 10, 10), [])
        self.assertEqual(squarify([1, 2], 0, 0, 0, 10), [(0, 0, 0.0, 0.0)] * 2)


class TreemapModelTests(unittest.TestCase):
    def test_categories(self):
        cat = treemap.CATEGORIES
        self.assertEqual(cat[treemap.category_of('.mp4')], 'Video')
        self.assertEqual(cat[treemap.category_of('.dll')], 'Apps & system')
        self.assertEqual(treemap.category_of('.unknownext'), treemap.OTHER)
        self.assertEqual(treemap.category_of(''), treemap.OTHER)

    def test_dominant_category_propagates_up(self):
        root = scanner.DirNode('R')
        vids = scanner.DirNode('vids', root)
        docs = scanner.DirNode('docs', root)
        root.dirs = [vids, docs]
        for node, name, size in ((vids, 'a.MP4', 9000), (vids, 'b.txt', 10),
                                 (docs, 'c.pdf', 500), (docs, 'd.docx', 400), (root, 'e.zip', 100)):
            node.names.append(name); node.sizes.append(size); node.allocs.append(size)
        treemap.assign_categories(root, scanner.walk)
        cat = treemap.CATEGORIES
        self.assertEqual(cat[vids.cat], 'Video')
        self.assertEqual(cat[docs.cat], 'Documents')
        self.assertEqual(cat[root.cat], 'Video')       # 9000 video bytes dominate
        empty = scanner.DirNode('empty')
        treemap.assign_categories(empty, scanner.walk)
        self.assertEqual(empty.cat, treemap.OTHER)

    def test_split_others_preserves_total(self):
        vals = [5000, 3000, 1000] + [10] * 50
        total = sum(vals) + 777                       # entries not listed also count
        k, others = treemap.split_others(vals, total, area=100 * 100, max_tiles=120, min_area=600)
        self.assertEqual(k, 3)                        # 1000/10277*10000 = 973 px² >= 600; 10 -> 9.7 px² < 600
        self.assertEqual(sum(vals[:k]) + others, total)
        k2, o2 = treemap.split_others(vals, total, area=100 * 100, max_tiles=1, min_area=0)
        self.assertEqual((k2, o2), (1, total - 5000))
        self.assertEqual(treemap.split_others([], 0, 100), (0, 0))
        self.assertEqual(treemap.split_others([7], 7, 100, min_area=1), (1, 0))   # no empty Others


if __name__ == '__main__':
    unittest.main()
