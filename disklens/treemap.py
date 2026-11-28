"""Treemap model: squarified layout, file categories and small-item grouping. No GUI code."""

CATEGORIES = ('Video', 'Audio', 'Images', 'Documents', 'Archives', 'Disk images',
              'Apps & system', 'Code', 'Data & logs', 'Other')
OTHER = len(CATEGORIES) - 1
_EXT_CAT = {}
for _cat, _exts in enumerate((
        'mp4 mkv avi mov wmv webm m4v flv mpg mpeg ts vob 3gp',
        'mp3 wav flac aac ogg m4a wma opus aiff mid',
        'jpg jpeg png gif bmp tif tiff webp heic raw cr2 nef arw dng psd svg ico',
        'pdf doc docx xls xlsx ppt pptx txt md rtf odt ods odp csv epub one',
        'zip rar 7z tar gz tgz bz2 xz zst cab lz4',
        'iso img vhd vhdx vmdk vdi qcow2 wim esd swm',
        'exe dll sys msi msp drv ocx mui efi so cpl scr appx msix',
        'py pyc js mjs ts tsx jsx java class jar c cpp h hpp cs go rs html css scss json xml '
        'yml yaml toml ipynb sh ps1 bat cmd php rb lua sql pdb lib obj o a node',
        'db sqlite sqlite3 mdb accdb ldb log etl evtx bak tmp cache dat pak pst ost edb blob idx bin')):
    for _e in _exts.split():
        _EXT_CAT['.' + _e] = _cat


def category_of(ext):
    """Category index for a lower-case extension such as '.mp4' ('' = none)."""
    return _EXT_CAT.get(ext, OTHER)


def assign_categories(root, walk):
    """Set node.cat on every folder to its dominant category by allocated bytes.

    One bottom-up pass; per-folder sums are dropped as soon as the parent has used them.
    """
    n = len(CATEGORIES)
    cache = {}
    pending = {}
    for node in reversed(list(walk(root))):       # children before their parent
        acc = [0] * n
        for name, a in zip(node.names, node.allocs):
            i = name.rfind('.')
            ext = name[i:].lower() if i > 0 else ''
            c = cache.get(ext)
            if c is None:
                c = cache[ext] = category_of(ext)
            acc[c] += a
        for d in node.dirs:
            sub = pending.pop(id(d), None)
            if sub:
                for k in range(n):
                    acc[k] += sub[k]
        node.cat = max(range(n), key=acc.__getitem__) if any(acc) else OTHER
        pending[id(node)] = acc
    return root


def split_others(values, total, area, max_tiles=120, min_area=600.0):
    """Decide which entries get their own tile.

    `values` are the largest entries, sorted descending; `total` is the full size of
    the folder (it may include entries not listed). Returns (k, others): values[:k]
    get tiles and `others` = total - sum(values[:k]) goes into one "Others" tile,
    so the drawn areas always add up to the folder's total.
    """
    if total <= 0 or area <= 0:
        return 0, 0
    scale = area / total
    k = 0
    while k < len(values) and k < max_tiles and values[k] * scale >= min_area:
        k += 1
    return k, total - sum(values[:k])


def _worst(largest, smallest, total, side):
    s2, w2 = total * total, side * side
    return max(w2 * largest / s2, s2 / (w2 * smallest))


def squarify(values, x, y, w, h):
    """Lay out positive `values` (sorted descending) in the rect (x, y, w, h).

    Returns one (x, y, w, h) per value, in the same order. Areas are
    proportional to the values and together fill the rectangle.
    """
    total = sum(values)
    if not values or total <= 0 or w <= 0 or h <= 0:
        return [(x, y, 0.0, 0.0) for _ in values]
    scale = w * h / total
    areas = [v * scale for v in values]
    rects = []
    i, n = 0, len(areas)
    while i < n:
        side = min(w, h)
        if side <= 0:   # float rounding exhausted the rect
            rects.extend((x, y, 0.0, 0.0) for _ in range(n - i))
            break
        row_sum = rmax = rmin = areas[i]
        worst = _worst(rmax, rmin, row_sum, side)
        j = i + 1
        while j < n:   # track the row's true max/min, so any order (e.g. "Others" last) lays out well
            a = areas[j]
            s, nmax, nmin = row_sum + a, max(rmax, a), min(rmin, a)
            nw = _worst(nmax, nmin, s, side)
            if nw > worst:
                break
            row_sum, rmax, rmin, worst, j = s, nmax, nmin, nw, j + 1
        if w >= h:   # place the row as a column on the left
            cw = row_sum / h
            yy = y
            for k in range(i, j):
                hh = areas[k] / cw
                rects.append((x, yy, cw, hh))
                yy += hh
            x, w = x + cw, max(0.0, w - cw)
        else:        # place the row along the top
            rh = row_sum / w
            xx = x
            for k in range(i, j):
                ww = areas[k] / rh
                rects.append((xx, y, ww, rh))
                xx += ww
            y, h = y + rh, max(0.0, h - rh)
        i = j
    return rects
