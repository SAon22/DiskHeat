"""DiskLens Tkinter GUI. All heavy work runs in background threads; the UI polls."""
import ctypes
import heapq
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from operator import itemgetter
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from . import scanner as sc
from .treemap import CATEGORIES, OTHER, assign_categories, category_of, split_others, squarify

FILE_ROWS_PER_DIR = 300      # files shown per folder in the tree (largest first)
BIG_FILES = 1000
MAX_TILES = 120              # treemap: most tiles shown for one folder
MIN_TILE_AREA = 600          # treemap: smaller entries (px²) go into "Others"
LABEL_SIZES = (20, 16, 13, 11, 10, 9, 8)   # treemap label font sizes tried, largest first

LABEL_SIZES_INNER = (13, 11, 10, 9, 8)       # labels inside a nested folder
INNER_MIN_AREA = 450                         # nested level: smaller entries go into "Others"
INNER_MAX_TILES = 40

# TradingView-like palette. "accent" is used sparingly: primary button, progress, selection.
THEMES = {
    'dark': dict(bg='#131722', panel='#181c27', alt='#222736', hover_bg='#2a3042', border='#2a2e39',
                 fg='#d1d4dc', strong='#f0f3fa', dim='#787b86', accent='#2962ff',
                 accent_hi='#3d71ff', accent_soft='#1f2b4d', err='#f7525f',
                 gap='#131722', group='#1b2030', others='#262b38', hover='#ffffff', sel='#8fb0ff',
                 tint=-0.22, band=0.28),
    'light': dict(bg='#f4f5f8', panel='#ffffff', alt='#eceef3', hover_bg='#e2e5ec', border='#e0e3eb',
                  fg='#131722', strong='#000000', dim='#6a6d78', accent='#2962ff',
                  accent_hi='#1e53e5', accent_soft='#dce6ff', err='#d32f2f',
                  gap='#ffffff', group='#eef0f4', others='#e3e6ec', hover='#000000', sel='#2962ff',
                  tint=0.06, band=-0.28),
}


def fmt_size(n):
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{int(n)} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def fmt_time(s):
    if s < 60:
        return f'{s:.1f} s'
    m, s = divmod(int(s), 60)
    return f'{m}:{s:02d}'


# Muted base colors, one per treemap.CATEGORIES entry.
CAT_COLORS = ('#a35a6c', '#ad8a4e', '#4f957c', '#5277b0', '#8869ac',
              '#ad6a4c', '#6d964f', '#4a8fa3', '#958d55', '#6c7480')


def mix(c1, c2, t):
    """Blend hex color c1 toward c2 by t (0..1)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return '#' + ''.join(f'{round(x + (y - x) * t):02x}' for x, y in zip(a, b))


def shade(c, amount):
    """Lighten (amount > 0) or darken (amount < 0) a hex color."""
    return mix(c, '#ffffff', amount) if amount > 0 else mix(c, '#000000', -amount)


def text_on(c):
    r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
    return '#141414' if 0.299 * r + 0.587 * g + 0.114 * b > 150 else '#ffffff'


def open_in_explorer(path):
    """Open the containing folder with the item selected. Read-only."""
    if os.path.exists(path):
        subprocess.Popen(f'explorer /select,"{path}"')
    elif os.path.isdir(os.path.dirname(path)):
        subprocess.Popen(['explorer', os.path.dirname(path)])
    else:
        messagebox.showwarning('DiskLens', f'No longer exists:\n{path}')


class App:
    def __init__(self, root, initial_path=None):
        self.root = root
        root.title('DiskLens')
        root.geometry('1300x820')
        root.minsize(820, 520)
        self.style = ttk.Style(root)
        self.style.theme_use('clam')
        self.theme = 'dark'                  # dark by default; light via the toolbar toggle
        self.t = THEMES['dark']
        self._setup_fonts()
        self.scanner = self.thread = self.result = None
        self.tree_root = self.view = None
        self.used = None
        self.items = {}                   # dir-tree iid -> (node, file index | None=dir | -1=summary)
        self.sort_col, self.sort_rev = 'alloc', True
        self.tables = {}
        self.swatches = {}
        self.dup_cancel = None
        self._redraw_job = None
        self.metric_var = tk.StringVar(value='Allocated')
        self.depth_var = tk.IntVar(value=2)  # treemap nesting: 1 or 2 levels
        self.rules = []                      # 1 px divider lines (recolored with the theme)
        self.tiles, self.hover = [], None
        self._tm_cache = {}
        self._fonts = {}
        self._build()
        self.tip = tk.Toplevel(root)               # treemap tooltip
        self.tip.overrideredirect(True)
        self.tip.withdraw()
        self.tip_frame = tk.Frame(self.tip, highlightthickness=1, padx=12, pady=9)
        self.tip_frame.pack()
        self.apply_theme()
        root.after(50, lambda: self._dark_titlebar(self.theme == 'dark'))
        if initial_path:
            self.path_var.set(initial_path)
            root.after(300, self.start_scan)

    # ------------------------------------------------------------------ layout
    def _setup_fonts(self):
        fams = set(tkfont.families())
        ui = 'Segoe UI' if 'Segoe UI' in fams else tkfont.nametofont('TkDefaultFont').actual('family')
        self.semi = 'Segoe UI Semibold' if 'Segoe UI Semibold' in fams else ui
        self.ui_family = ui
        for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont'):
            tkfont.nametofont(name).configure(family=ui, size=10)
        tkfont.nametofont('TkHeadingFont').configure(family=self.semi, size=9, weight='normal')
        self.f_caption = tkfont.Font(family=ui, size=8)
        self.f_value = tkfont.Font(family=self.semi, size=15)
        self.f_title = tkfont.Font(family=self.semi, size=10)

    def _rule(self, parent):
        line = tk.Frame(parent, height=1, bd=0)
        self.rules.append(line)
        return line

    @property
    def metric(self):
        return 'alloc' if self.metric_var.get() == 'Allocated' else 'size'

    def _build(self):
        r = self.root
        # Toolbar: location + actions on the left, export / theme on the right.
        top = ttk.Frame(r, padding=(16, 12, 16, 12))
        top.pack(fill='x')
        drives = os.listdrives() if hasattr(os, 'listdrives') else []
        self.path_var = tk.StringVar(value=drives[0] if drives else os.getcwd())
        self.path_box = ttk.Combobox(top, textvariable=self.path_var, values=drives, width=52)
        self.path_box.pack(side='left')
        self.path_box.bind('<Return>', lambda e: self.start_scan())
        ttk.Button(top, text='Browse', command=self.browse).pack(side='left', padx=(6, 0))
        self.scan_btn = ttk.Button(top, text='Scan', style='Accent.TButton', command=self.start_scan)
        self.scan_btn.pack(side='left', padx=(12, 0))
        self.cancel_btn = ttk.Button(top, text='Cancel', command=self.cancel_scan, state='disabled')
        self.cancel_btn.pack(side='left', padx=(6, 0))
        self.theme_btn = ttk.Button(top, text='Light theme', command=self.toggle_theme)
        self.theme_btn.pack(side='right')
        self.export_btn = ttk.Button(top, text='Export CSV', command=self.export_csv, state='disabled')
        self.export_btn.pack(side='right', padx=(0, 6))
        self._rule(r).pack(fill='x')

        # Storage summary: compact cards + progress.
        summ = ttk.Frame(r, padding=(16, 10, 16, 10))
        summ.pack(fill='x')
        self.cards = {}
        for key, caption in (('size', 'TOTAL SIZE'), ('alloc', 'ALLOCATED'), ('files', 'FILES'),
                             ('dirs', 'FOLDERS'), ('time', 'SCAN TIME')):
            card = ttk.Frame(summ)
            card.pack(side='left', padx=(0, 36))
            ttk.Label(card, text=caption, style='Caption.TLabel').pack(anchor='w')
            var = self.cards[key] = tk.StringVar(value='—')
            ttk.Label(card, textvariable=var, style='Value.TLabel').pack(anchor='w')
        side = ttk.Frame(summ)
        side.pack(side='right', fill='y')
        self.stats_var = tk.StringVar(value='Choose a drive or folder and press Scan · read-only')
        ttk.Label(side, textvariable=self.stats_var, style='Dim.TLabel').pack(anchor='e', pady=(2, 0))
        self.progress = ttk.Progressbar(side, length=280, mode='determinate', maximum=100,
                                        style='Thin.Horizontal.TProgressbar')
        # shown only while scanning (see start_scan / _poll)

        self.status_var = tk.StringVar()
        ttk.Label(r, textvariable=self.status_var, style='Status.TLabel', anchor='w').pack(side='bottom', fill='x')

        pane = ttk.PanedWindow(r, orient='horizontal')
        pane.pack(fill='both', expand=True, padx=16, pady=(0, 8))

        # Directory tree
        left = ttk.Frame(pane)
        pane.add(left, weight=2)
        cols = ('size', 'alloc', 'pct', 'files', 'dirs')
        self.tree = ttk.Treeview(left, columns=cols, selectmode='browse')
        self.heads = {'#0': 'Name', 'size': 'Size', 'alloc': 'Allocated', 'pct': '%',
                      'files': 'Files', 'dirs': 'Folders'}
        widths = {'#0': 250, 'size': 82, 'alloc': 82, 'pct': 52, 'files': 72, 'dirs': 64}
        for c in ('#0',) + cols:
            self.tree.heading(c, text=self.heads[c], command=lambda c=c: self.sort_tree(c))
            self.tree.column(c, width=widths[c], anchor='w' if c == '#0' else 'e', stretch=c == '#0')
        self._scrolled(left, self.tree)
        self.tree.bind('<<TreeviewOpen>>', self._on_open)
        self.tree.bind('<<TreeviewSelect>>', self._on_tree_select)
        self.tree.bind('<Button-3>', self._on_tree_menu)

        # Right side tabs
        nb = self.nb = ttk.Notebook(pane)
        pane.add(nb, weight=3)
        tm = ttk.Frame(nb)
        nb.add(tm, text='Treemap')
        tbar = ttk.Frame(tm, padding=(8, 8, 8, 8))
        tbar.pack(fill='x')
        self.up_btn = ttk.Button(tbar, text='↑', width=3, command=self.zoom_up, state='disabled')
        self.up_btn.pack(side='left')
        bar_h = tkfont.nametofont('TkDefaultFont').metrics('linespace') + 14
        # Segmented controls: nesting depth and size metric.
        for label, var, options in (('Depth', self.depth_var, (('1', 1), ('2', 2))),
                                    ('Size', self.metric_var, (('Allocated', 'Allocated'),
                                                               ('Logical', 'Logical')))):
            seg = ttk.Frame(tbar)
            seg.pack(side='right', padx=(14, 0))
            ttk.Label(seg, text=label.upper(), style='Caption.TLabel').pack(side='left', padx=(0, 6))
            for text, value in options:
                ttk.Radiobutton(seg, text=text, value=value, variable=var, style='Seg.Toolbutton',
                                command=self.redraw).pack(side='left')
        self.view_var = tk.StringVar()
        ttk.Label(tbar, textvariable=self.view_var, style='Dim.TLabel').pack(side='right', padx=(10, 0))
        self.crumbs = ttk.Frame(tbar, height=bar_h)  # breadcrumb: one button per ancestor
        self.crumbs.pack_propagate(False)            # never widen the window; clip instead
        self.crumbs.pack(side='left', padx=8, fill='x', expand=True)
        self.legend = ttk.Frame(tm, height=bar_h, padding=(8, 0))
        self.legend.pack_propagate(False)
        self.legend.pack(side='bottom', fill='x')
        self.canvas = tk.Canvas(tm, highlightthickness=0, cursor='hand2')
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Configure>', self.redraw)
        self.canvas.bind('<Motion>', self._on_tm_motion)
        self.canvas.bind('<Leave>', lambda e: self._set_hover(None))
        self.canvas.bind('<Button-1>', self._on_tm_click)
        self.canvas.bind('<Double-1>', self._on_tm_double)
        self.canvas.bind('<Button-3>', self._on_tm_menu)

        self.big = self._table(nb, 'Largest files', [
            ('name', 'File', 220, 'w'), ('size', 'Size', 80, 'e'),
            ('alloc', 'Allocated', 80, 'e'), ('folder', 'Folder', 420, 'w')])
        self.ext = self._table(nb, 'Extensions', [
            ('ext', 'Extension', 120, 'w'), ('cat', 'Category', 110, 'w'),
            ('count', 'Files', 80, 'e'), ('size', 'Size', 90, 'e'),
            ('alloc', 'Allocated', 90, 'e'), ('pct', '% of allocated', 100, 'e')], tree_col=True)

        dup = ttk.Frame(nb)
        nb.add(dup, text='Duplicates')
        dbar = ttk.Frame(dup, padding=(0, 4))
        dbar.pack(fill='x')
        ttk.Label(dbar, text='Minimum size:').pack(side='left')
        self.dup_min = tk.StringVar(value='1 MB')
        ttk.Combobox(dbar, textvariable=self.dup_min, state='readonly', width=8,
                     values=('1 KB', '100 KB', '1 MB', '10 MB', '100 MB')).pack(side='left', padx=4)
        self.dup_btn = ttk.Button(dbar, text='Find duplicates', command=self.find_dups, state='disabled')
        self.dup_btn.pack(side='left', padx=4)
        self.dup_stop = ttk.Button(dbar, text='Stop', command=self.cancel_dups, state='disabled')
        self.dup_stop.pack(side='left')
        self.dup_var = tk.StringVar(value='Compares size, then content hash (BLAKE2). Reads files only.')
        ttk.Label(dbar, textvariable=self.dup_var).pack(side='left', padx=8)
        dframe = ttk.Frame(dup)
        dframe.pack(fill='both', expand=True)
        self.dup = ttk.Treeview(dframe, columns=('size', 'wasted'), selectmode='browse')
        self.dup.heading('#0', text='Group / file')
        self.dup.heading('size', text='File size')
        self.dup.heading('wasted', text='Wasted')
        self.dup.column('#0', width=520)
        self.dup.column('size', width=90, anchor='e', stretch=False)
        self.dup.column('wasted', width=90, anchor='e', stretch=False)
        self._scrolled(dframe, self.dup)
        self.dup.bind('<Double-1>', lambda e: self._dup_path() and open_in_explorer(self._dup_path()))
        self.dup.bind('<Button-3>', lambda e: self._row_menu(e, self.dup, self._dup_path))

        self.errs = self._table(nb, 'Errors', [('path', 'Path', 520, 'w'), ('msg', 'Problem', 220, 'w')])

    def _scrolled(self, parent, widget):
        ys = ttk.Scrollbar(parent, orient='vertical', command=widget.yview)
        xs = ttk.Scrollbar(parent, orient='horizontal', command=widget.xview)
        widget.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        widget.grid(row=0, column=0, sticky='nsew')
        ys.grid(row=0, column=1, sticky='ns')
        xs.grid(row=1, column=0, sticky='ew')
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)

    def _table(self, nb, title, cols, tree_col=False):
        """A flat, sortable list. Rows are set later with _fill_table()."""
        f = ttk.Frame(nb)
        nb.add(f, text=title)
        ids = [c[0] for c in cols]
        tv = ttk.Treeview(f, columns=ids[1:] if tree_col else ids,
                          show='tree headings' if tree_col else 'headings', selectmode='browse')
        for i, (cid, text, w, anchor) in enumerate(cols):
            key = '#0' if tree_col and i == 0 else cid
            tv.heading(key, text=text, command=lambda tv=tv, cid=cid: self._sort_table(tv, cid))
            tv.column(key, width=w, anchor=anchor, stretch=anchor == 'w')
        self._scrolled(f, tv)
        self.tables[tv] = dict(rows=[], cols=ids, col=None, rev=False, tree_col=tree_col,
                               values=None, keys=None, path=None, image=None)
        tv.bind('<Double-1>', lambda e, tv=tv: self._table_open(tv))
        tv.bind('<Button-3>', lambda e, tv=tv: self._row_menu(e, tv, lambda: self._table_path(tv)))
        return tv

    def _fill_table(self, tv, rows=None, **spec):
        t = self.tables[tv]
        t.update(spec)
        if rows is not None:
            t['rows'] = list(rows)
        tv.delete(*tv.get_children())
        for i, row in enumerate(t['rows']):
            vals = t['values'](row)
            kw = {'image': t['image'](row)} if t['image'] else {}
            if t['tree_col']:
                tv.insert('', 'end', iid=str(i), text=vals[0], values=vals[1:], **kw)
            else:
                tv.insert('', 'end', iid=str(i), values=vals, **kw)

    def _sort_table(self, tv, col):
        t = self.tables[tv]
        if not t['rows']:
            return
        t['rev'] = not t['rev'] if t['col'] == col else col not in ('name', 'folder', 'ext', 'path', 'msg')
        t['col'] = col
        t['rows'].sort(key=t['keys'][col], reverse=t['rev'])
        self._fill_table(tv)

    def _table_path(self, tv):
        t = self.tables[tv]
        sel = tv.selection()
        return t['path'](t['rows'][int(sel[0])]) if sel and t['path'] else None

    def _table_open(self, tv):
        p = self._table_path(tv)
        if p:
            open_in_explorer(p)

    def _row_menu(self, event, tv, get_path):
        row = tv.identify_row(event.y)
        if not row:
            return
        tv.selection_set(row)
        path = get_path()
        if path:
            self._popup(event, path)

    def _popup(self, event, path, node=None):
        t = self.t
        m = tk.Menu(self.root, tearoff=0, bg=t['panel'], fg=t['fg'], bd=0, relief='flat',
                    activebackground=t['accent_soft'], activeforeground=t['strong'])
        m.add_command(label='Open containing folder in Explorer', command=lambda: open_in_explorer(path))
        m.add_command(label='Copy path', command=lambda: (self.root.clipboard_clear(),
                                                          self.root.clipboard_append(path)))
        if node is not None:
            m.add_command(label='Show in treemap', command=lambda: (self.nb.select(0), self.zoom(node)))
        m.tk_popup(event.x_root, event.y_root)

    # ------------------------------------------------------------------ theme
    def toggle_theme(self):
        self.theme = 'dark' if self.theme == 'light' else 'light'
        self.theme_btn.configure(text='Light theme' if self.theme == 'dark' else 'Dark theme')
        self.apply_theme()

    def apply_theme(self):
        """Flat, low-chrome ttk styling. Panels are separated by tone, not by borders."""
        t = self.t = THEMES[self.theme]
        s = self.style
        s.configure('.', background=t['bg'], foreground=t['fg'], fieldbackground=t['alt'],
                    bordercolor=t['border'], lightcolor=t['bg'], darkcolor=t['bg'],
                    troughcolor=t['alt'], selectbackground=t['accent_soft'],
                    selectforeground=t['strong'], insertcolor=t['fg'], arrowcolor=t['dim'],
                    focuscolor=t['bg'], relief='flat')
        # Buttons
        s.configure('TButton', background=t['alt'], foreground=t['fg'], padding=(14, 6),
                    borderwidth=0, focusthickness=0, lightcolor=t['alt'], darkcolor=t['alt'],
                    bordercolor=t['alt'])
        s.map('TButton', background=[('disabled', t['bg']), ('pressed', t['border']),
                                     ('active', t['hover_bg'])],
              lightcolor=[('disabled', t['bg']), ('active', t['hover_bg'])],
              darkcolor=[('disabled', t['bg']), ('active', t['hover_bg'])],
              bordercolor=[('disabled', t['border'])],
              foreground=[('disabled', t['dim'])])
        s.configure('Accent.TButton', background=t['accent'], foreground='#ffffff',
                    lightcolor=t['accent'], darkcolor=t['accent'], bordercolor=t['accent'])
        s.map('Accent.TButton', background=[('disabled', t['alt']), ('active', t['accent_hi'])],
              lightcolor=[('disabled', t['alt']), ('active', t['accent_hi'])],
              darkcolor=[('disabled', t['alt']), ('active', t['accent_hi'])],
              bordercolor=[('disabled', t['alt']), ('active', t['accent_hi'])],
              foreground=[('disabled', t['dim'])])
        s.configure('Seg.Toolbutton', background=t['alt'], foreground=t['dim'], padding=(10, 4),
                    borderwidth=0, lightcolor=t['alt'], darkcolor=t['alt'], bordercolor=t['alt'])
        s.map('Seg.Toolbutton',
              background=[('selected', t['accent_soft']), ('active', t['hover_bg'])],
              lightcolor=[('selected', t['accent_soft']), ('active', t['hover_bg'])],
              darkcolor=[('selected', t['accent_soft']), ('active', t['hover_bg'])],
              bordercolor=[('selected', t['accent_soft']), ('active', t['hover_bg'])],
              foreground=[('selected', t['strong']), ('active', t['fg'])])
        s.configure('Crumb.TButton', background=t['bg'], foreground=t['dim'], padding=(4, 2),
                    lightcolor=t['bg'], darkcolor=t['bg'], bordercolor=t['bg'])
        s.map('Crumb.TButton', background=[('active', t['alt'])], lightcolor=[('active', t['alt'])],
              darkcolor=[('active', t['alt'])], bordercolor=[('active', t['alt'])],
              foreground=[('disabled', t['strong']), ('active', t['fg'])])
        # Inputs
        s.configure('TCombobox', fieldbackground=t['alt'], background=t['alt'], foreground=t['fg'],
                    bordercolor=t['border'], lightcolor=t['alt'], darkcolor=t['alt'],
                    arrowcolor=t['dim'], padding=(8, 5), arrowsize=12)
        s.map('TCombobox', fieldbackground=[('readonly', t['alt'])],
              bordercolor=[('focus', t['accent'])], lightcolor=[('focus', t['alt'])],
              foreground=[('readonly', t['fg'])], selectbackground=[('!focus', t['alt'])],
              selectforeground=[('!focus', t['fg'])])
        # Tree / tables
        rowh = tkfont.nametofont('TkDefaultFont').metrics('linespace') + 10
        s.layout('Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])   # no outer border
        s.configure('Treeview', background=t['panel'], fieldbackground=t['panel'],
                    foreground=t['fg'], rowheight=rowh, borderwidth=0, indent=16)
        s.map('Treeview', background=[('selected', t['accent_soft'])],
              foreground=[('selected', t['strong'])])
        s.configure('Treeview.Heading', background=t['panel'], foreground=t['dim'], padding=(8, 6),
                    borderwidth=0, lightcolor=t['panel'], darkcolor=t['panel'], bordercolor=t['border'])
        s.map('Treeview.Heading', background=[('active', t['alt'])], foreground=[('active', t['fg'])],
              lightcolor=[('active', t['alt'])], darkcolor=[('active', t['alt'])])
        s.configure('Treeview.Item', indicatorsize=10)
        # Tabs: quiet when unselected, panel-colored when selected (joins the content below)
        s.configure('TNotebook', background=t['bg'], borderwidth=0, tabmargins=(0, 0, 0, 0),
                    lightcolor=t['bg'], darkcolor=t['bg'], bordercolor=t['bg'])
        s.configure('TNotebook.Tab', background=t['bg'], foreground=t['dim'], padding=(16, 7),
                    borderwidth=0, lightcolor=t['bg'], darkcolor=t['bg'], bordercolor=t['bg'])
        s.map('TNotebook.Tab', background=[('selected', t['panel']), ('active', t['alt'])],
              lightcolor=[('selected', t['panel']), ('active', t['alt'])],
              darkcolor=[('selected', t['panel'])], bordercolor=[('selected', t['panel'])],
              foreground=[('selected', t['strong']), ('active', t['fg'])],
              expand=[('selected', (0, 0, 0, 0))])
        s.configure('TFrame', background=t['bg'])
        s.layout('TNotebook.Tab', [('Notebook.tab', {'sticky': 'nswe', 'children': [   # no focus ring
            ('Notebook.padding', {'side': 'top', 'sticky': 'nswe', 'children': [
                ('Notebook.label', {'side': 'top', 'sticky': ''})]})]})])
        # Misc
        s.configure('Thin.Horizontal.TProgressbar', thickness=4, background=t['accent'],
                    troughcolor=t['alt'], bordercolor=t['alt'], lightcolor=t['accent'],
                    darkcolor=t['accent'])
        for orient in ('Vertical', 'Horizontal'):
            s.configure(f'{orient}.TScrollbar', background=t['alt'], troughcolor=t['panel'],
                        bordercolor=t['panel'], lightcolor=t['alt'], darkcolor=t['alt'],
                        arrowcolor=t['dim'], gripcount=0, arrowsize=11)
            s.map(f'{orient}.TScrollbar', background=[('active', t['hover_bg'])])
        s.configure('TPanedwindow', background=t['bg'])
        s.configure('Sash', sashthickness=8, gripcount=0, background=t['bg'],
                    lightcolor=t['bg'], bordercolor=t['bg'])
        s.configure('TLabel', background=t['bg'], foreground=t['fg'])
        s.configure('Dim.TLabel', foreground=t['dim'])
        s.configure('Caption.TLabel', foreground=t['dim'], font=self.f_caption)
        s.configure('Value.TLabel', foreground=t['strong'], font=self.f_value)
        s.configure('Status.TLabel', foreground=t['dim'], background=t['bg'], padding=(16, 4, 16, 6))
        s.configure('Legend.TLabel', foreground=t['dim'], padding=(0, 0, 12, 0))
        self.root.configure(bg=t['bg'])
        for line in self.rules:
            line.configure(bg=t['border'])
        self.root.option_add('*TCombobox*Listbox.background', t['panel'])
        self.root.option_add('*TCombobox*Listbox.foreground', t['fg'])
        self.root.option_add('*TCombobox*Listbox.selectBackground', t['accent_soft'])
        self.root.option_add('*TCombobox*Listbox.selectForeground', t['strong'])
        self.root.option_add('*TCombobox*Listbox.borderWidth', 0)
        self.canvas.configure(bg=t['gap'])
        self.tip_frame.configure(bg=t['panel'], highlightbackground=t['border'],
                                 highlightcolor=t['border'])
        for tv in [self.tree, self.dup, *self.tables]:
            tv.tag_configure('err', foreground=t['err'])
        self._dark_titlebar(self.theme == 'dark')
        self.redraw()

    def _dark_titlebar(self, on):
        try:
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            val = ctypes.c_int(1 if on else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), 4)
        except Exception:
            pass

    # ------------------------------------------------------------------ scan
    def browse(self):
        d = filedialog.askdirectory(initialdir=self.path_var.get() or None)
        if d:
            self.path_var.set(os.path.normpath(d))

    def start_scan(self):
        if self.thread and self.thread.is_alive():
            return
        path = self.path_var.get().strip().strip('"')
        if not os.path.isdir(path):
            messagebox.showerror('DiskLens', f'Not a folder:\n{path}')
            return
        path = os.path.abspath(path)
        self.cancel_dups()
        self._clear()
        self.scanner = sc.Scanner(path)
        self.result = None
        self.used = None
        if os.path.ismount(path):        # whole drive: real progress vs. used space
            try:
                self.used = shutil.disk_usage(path).used
            except OSError:
                pass
        self.progress.stop()
        self.progress.pack(anchor='e', pady=(8, 0))
        self.progress.configure(mode='determinate' if self.used else 'indeterminate', value=0)
        if not self.used:
            self.progress.start(12)
        self.scan_btn.configure(state='disabled')
        self.cancel_btn.configure(state='normal')
        self.export_btn.configure(state='disabled')
        self.dup_btn.configure(state='disabled')
        self.thread = threading.Thread(target=self._scan_worker, daemon=True)
        self.thread.start()
        self._poll()

    def _scan_worker(self):
        try:
            root = self.scanner.run()
            assign_categories(root, sc.walk)        # treemap colors (one pass, in this thread)
            self.result = (root, sc.largest_files(root, BIG_FILES), sc.extension_stats(root))
        except Exception as e:
            self.result = e

    def cancel_scan(self):
        if self.scanner:
            self.scanner.cancel()
            self.cancel_btn.configure(state='disabled')
            self.stats_var.set('Cancelling…')

    def _update_cards(self, s, root=None):
        el = s.elapsed()
        self.cards['size'].set(fmt_size(root.size if root else s.bytes))
        self.cards['alloc'].set(fmt_size(root.alloc if root else s.alloc_bytes))
        self.cards['files'].set(f'{(root.file_count if root else s.file_count):,}')
        self.cards['dirs'].set(f'{(root.dir_count if root else s.dir_count):,}')
        self.cards['time'].set(fmt_time(el))

    def _stats_text(self, s):
        el = s.elapsed()
        rate = s.file_count / el if el > 0 else 0
        return (f'{rate:,.0f} files/s  ·  {s.error_count:,} errors  ·  '
                f'{s.link_count:,} links skipped')

    def _poll(self):
        s = self.scanner
        if self.thread.is_alive():
            self._update_cards(s)
            if not s.cancelled:
                self.stats_var.set('Scanning  ·  ' + self._stats_text(s))
            if self.used:
                self.progress['value'] = min(99, s.alloc_bytes / self.used * 100)
            self.status_var.set('Scanning ' + sc.display_path(s.current))
            self.root.after(100, self._poll)
            return
        self.progress.stop()
        self.progress.configure(mode='determinate')
        self.progress.pack_forget()
        self.scan_btn.configure(state='normal')
        self.cancel_btn.configure(state='disabled')
        res = self.result
        if isinstance(res, Exception):
            self.progress['value'] = 0
            self.stats_var.set(f'Scan failed: {res}')
            messagebox.showerror('DiskLens', f'Scan failed:\n{res}')
            return
        root, big, exts = res
        self.progress['value'] = 100
        self.tree_root = root
        self._update_cards(s, root)
        prefix = 'Cancelled, partial results  ·  ' if s.cancelled else 'Completed  ·  '
        self.stats_var.set(prefix + self._stats_text(s))
        self.status_var.set(f'Cluster size {s.cluster:,} bytes. "Allocated" = space actually used '
                            f'on disk; "Size" = logical file length.')
        self._populate_tree()
        self._populate_lists(big, exts, s.errors, s.error_count)
        self.export_btn.configure(state='normal')
        self.dup_btn.configure(state='normal')
        self.zoom(root)

    def _clear(self):
        self.tree_root = self.view = None
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        for tv in self.tables:
            self._fill_table(tv, [], values=lambda r: (), image=None)
        self.dup.delete(*self.dup.get_children())
        self._tm_cache.clear()
        self._set_hover(None)
        self.tiles = []
        self.canvas.delete('all')
        self.view_var.set('')
        for v in self.cards.values():
            v.set('—')
        for w in self.crumbs.winfo_children() + self.legend.winfo_children():
            w.destroy()

    # ------------------------------------------------------------------ tree
    def _value(self, n, i):
        m = self.metric
        if i is None:
            return n.alloc if m == 'alloc' else n.size
        return (n.allocs if m == 'alloc' else n.sizes)[i]

    def _sort_key(self, item):
        n, i = item
        c = self.sort_col
        if c == '#0':
            return (n.name if i is None else n.names[i]).lower()
        if i is None:
            return {'size': n.size, 'alloc': n.alloc, 'pct': self._value(n, None),
                    'files': n.file_count, 'dirs': n.dir_count}[c]
        return {'size': n.sizes[i], 'alloc': n.allocs[i], 'pct': self._value(n, i),
                'files': 1, 'dirs': 0}[c]

    def _pct(self, n, i):
        parent = n.parent if i is None else n
        total = self._value(parent, None) if parent is not None else self._value(n, None)
        return f'{self._value(n, i) / total * 100:.1f}' if total else '0.0'

    def _insert(self, parent_iid, n, i):
        if i is None:
            iid = f'd{id(n)}'
            text = n.name + ('   ⚠ ' + n.error if n.error else '')
            self.tree.insert(parent_iid, 'end', iid=iid, text=text,
                             tags=('err',) if n.error else (),
                             values=(fmt_size(n.size), fmt_size(n.alloc), self._pct(n, None),
                                     f'{n.file_count:,}', f'{n.dir_count:,}'))
            if n.dirs or n.names:
                self.tree.insert(iid, 'end', iid=iid + '~', text='…')
        else:
            iid = f'f{id(n)}:{i}'
            self.tree.insert(parent_iid, 'end', iid=iid, text='   ' + n.names[i],
                             values=(fmt_size(n.sizes[i]), fmt_size(n.allocs[i]),
                                     self._pct(n, i), '', ''))
        self.items[iid] = (n, i)

    def _fill_children(self, iid, node):
        order = sorted(range(len(node.names)), key=node.allocs.__getitem__, reverse=True)
        rows = [(d, None) for d in node.dirs] + [(node, i) for i in order[:FILE_ROWS_PER_DIR]]
        rows.sort(key=self._sort_key, reverse=self.sort_rev)
        for n, i in rows:
            self._insert(iid, n, i)
        hidden = order[FILE_ROWS_PER_DIR:]
        if hidden:
            sid = f's{id(node)}'
            total = sum(node.sizes[i] for i in hidden)
            self.tree.insert(iid, 'end', iid=sid, text=f'   … {len(hidden):,} smaller files',
                             values=(fmt_size(total), fmt_size(sum(node.allocs[i] for i in hidden)),
                                     '', f'{len(hidden):,}', ''))
            self.items[sid] = (node, -1)

    def _open_iid(self, iid):
        if self.tree.exists(iid + '~'):
            self.tree.delete(iid + '~')
            self._fill_children(iid, self.items[iid][0])
        self.tree.item(iid, open=True)

    def _populate_tree(self):
        root = self.tree_root
        self._insert('', root, None)
        self._open_iid(f'd{id(root)}')

    def _on_open(self, _event):
        iid = self.tree.focus()
        if iid in self.items and self.items[iid][1] is None:
            self._open_iid(iid)

    def sort_tree(self, col):
        if col == self.sort_col:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_col, self.sort_rev = col, col != '#0'
        for c, text in self.heads.items():
            arrow = (' ▼' if self.sort_rev else ' ▲') if c == col else ''
            self.tree.heading(c, text=text + arrow)
        self._resort('')

    def _resort(self, parent):
        kids = [k for k in self.tree.get_children(parent)
                if k in self.items and self.items[k][1] != -1]
        kids.sort(key=lambda k: self._sort_key(self.items[k]), reverse=self.sort_rev)
        for idx, k in enumerate(kids):
            self.tree.move(k, parent, idx)
        for k in kids:
            if self.items[k][1] is None and not self.tree.exists(k + '~'):
                self._resort(k)

    def _item_path(self, n, i):
        return n.path() if i is None or i == -1 else n.file_path(i)

    def _on_tree_select(self, _event):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.items:
            return
        n, i = self.items[sel[0]]
        self.status_var.set(self._describe(n, i))
        self._highlight(n, i)

    def _on_tree_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if iid not in self.items:
            return
        self.tree.selection_set(iid)
        n, i = self.items[iid]
        self._popup(event, self._item_path(n, i), n if i is None else None)

    def reveal(self, n, i):
        """Expand the tree down to node n (and file i) and select it."""
        chain = []
        d = n
        while d is not None:
            chain.append(d)
            d = d.parent
        for d in reversed(chain):
            iid = f'd{id(d)}'
            if not self.tree.exists(iid):
                return
            if d is not n or i is not None:
                self._open_iid(iid)
        target = f'f{id(n)}:{i}' if i not in (None, -1) else f'd{id(n)}'
        if not self.tree.exists(target):
            target = f's{id(n)}' if self.tree.exists(f's{id(n)}') else f'd{id(n)}'
        self.tree.selection_set(target)
        self.tree.see(target)

    # ------------------------------------------------------------------ lists
    def _swatch(self, ext):
        img = self.swatches.get(ext)
        if img is None:
            img = self.swatches[ext] = tk.PhotoImage(width=12, height=12)
            img.put(CAT_COLORS[category_of(ext)], to=(0, 0, 12, 12))
        return img

    def _populate_lists(self, big, exts, errors, error_count):
        self._fill_table(
            self.big, big,
            values=lambda r: (r[2].names[r[3]], fmt_size(r[0]), fmt_size(r[1]), r[2].path()),
            keys={'name': lambda r: r[2].names[r[3]].lower(), 'size': itemgetter(0),
                  'alloc': itemgetter(1), 'folder': lambda r: r[2].path().lower()},
            path=lambda r: r[2].file_path(r[3]), image=None)
        total = sum(e[3] for e in exts) or 1
        self._fill_table(
            self.ext, exts,
            values=lambda r: (r[0] or '(no extension)', CATEGORIES[category_of(r[0])], f'{r[1]:,}',
                              fmt_size(r[2]), fmt_size(r[3]), f'{r[3] / total * 100:.1f} %'),
            keys={'ext': itemgetter(0), 'cat': lambda r: category_of(r[0]),
                  'count': itemgetter(1), 'size': itemgetter(2),
                  'alloc': itemgetter(3), 'pct': itemgetter(3)},
            path=None, image=lambda r: self._swatch(r[0]))
        self._fill_table(self.errs, errors, values=lambda r: r,
                         keys={'path': lambda r: r[0].lower(), 'msg': itemgetter(1)},
                         path=itemgetter(0), image=None)
        self.nb.tab(4, text=f'Errors ({error_count:,})' if error_count else 'Errors')

    # ------------------------------------------------------------------ treemap
    # Heatmap style. Level 1: the view's immediate children. With depth 2, folders
    # large enough become "sectors": a header strip plus their own children inside.
    # Each level shows its largest entries; the rest are summed into an "Others" tile,
    # so areas always add up to the parent's size.
    def zoom(self, node):
        if node is None:
            return
        self.view = node
        self.up_btn.configure(state='normal' if node.parent is not None else 'disabled')
        self._build_crumbs()
        self.redraw()

    def zoom_up(self):
        if self.view is not None and self.view.parent is not None:
            self.zoom(self.view.parent)

    def _build_crumbs(self):
        for w in self.crumbs.winfo_children():
            w.destroy()
        chain = []
        n = self.view
        while n is not None:
            chain.append(n)
            n = n.parent
        chain.reverse()
        shown = chain if len(chain) <= 6 else chain[:1] + [None] + chain[-4:]
        for k, n in enumerate(shown):
            if k:
                ttk.Label(self.crumbs, text='/', style='Dim.TLabel').pack(side='left', padx=1)
            if n is None:
                ttk.Label(self.crumbs, text='…', style='Dim.TLabel').pack(side='left', padx=3)
                continue
            text = n.name
            if len(text) > 32:                       # keep the breadcrumb on one line
                text = text[:4] + '…' + text[-26:] if n.parent is None else text[:15] + '…' + text[-14:]
            b = ttk.Button(self.crumbs, text=text, style='Crumb.TButton',
                           command=lambda n=n: self.zoom(n))
            if n is self.view:
                b.state(['disabled'])
            b.pack(side='left')

    def redraw(self, *_):
        if self._redraw_job:
            self.root.after_cancel(self._redraw_job)
        self._redraw_job = self.root.after(60, self.draw_treemap)

    def _children(self, node):
        """Largest immediate children as (value, kind, node, index), cached per node and metric.

        Uses partial selection (heapq), so folders with millions of files stay fast.
        """
        key = (id(node), self.metric)
        hit = self._tm_cache.get(key)
        if hit is None:
            vals = node.allocs if self.metric == 'alloc' else node.sizes
            idx = (heapq.nlargest(MAX_TILES, range(len(vals)), key=vals.__getitem__)
                   if len(vals) > MAX_TILES else range(len(vals)))
            cands = [(self._value(d, None), 'dir', d, None) for d in node.dirs]
            cands += [(vals[i], 'file', node, i) for i in idx]
            items = [c for c in heapq.nlargest(MAX_TILES, cands, key=itemgetter(0)) if c[0] > 0]
            hit = self._tm_cache[key] = (items, self._value(node, None))
        return hit

    def _tile_color(self, cat):
        if cat is None:
            return self.t['others']
        return shade(CAT_COLORS[cat], self.t['tint'])

    def _layout_level(self, node, x, y, w, h, level):
        """Tiles (not yet drawn) for node's children inside the rect (x, y, w, h)."""
        items, total = self._children(node)
        if total <= 0 or w < 2 or h < 2:
            return []
        max_tiles, min_area = (MAX_TILES, MIN_TILE_AREA) if level == 1 else (INNER_MAX_TILES, INNER_MIN_AREA)
        k, others = split_others([e[0] for e in items], total, w * h, max_tiles, min_area)
        entries = items[:k] + ([(others, 'others', node, None)] if others > 0 else [])
        tiles = []
        for (v, kind, n, i), (tx, ty, tw, th) in zip(entries, squarify([e[0] for e in entries], x, y, w, h)):
            if kind == 'dir':
                cat = n.cat if n.cat >= 0 else OTHER
            elif kind == 'file':
                cat = category_of(sc.ext_of(n.names[i]))
            else:
                cat = None
            tile = dict(x0=tx, y0=ty, x1=tx + tw, y1=ty + th, kind=kind, n=n, i=i, value=v,
                        cat=cat, color=self._tile_color(cat), level=level, parent=node, group=False)
            if kind == 'others':
                kept = entries[:-1]
                tile['count'] = len(node.dirs) + len(node.names) - len(kept)
                tile['files'] = node.file_count - sum(e[2].file_count if e[1] == 'dir' else 1 for e in kept)
            tiles.append(tile)
        return tiles

    def draw_treemap(self):
        self._redraw_job = None
        c = self.canvas
        self._set_hover(None)
        c.delete('all')
        self.tiles = []
        w, h = c.winfo_width(), c.winfo_height()
        if w < 20 or h < 20:
            return
        view = self.view
        msg = None
        if view is None:
            msg = 'Scan a drive or folder to see where the space goes'
        elif self._value(view, None) <= 0:
            msg = 'This folder is empty'
        if msg:
            c.create_text(w / 2, h / 2, text=msg, fill=self.t['dim'], font=self._font(11, False))
            self._build_legend({}, False)
            return
        self.view_var.set(f'{fmt_size(self._value(view, None))} in view')
        legend, has_others = {}, False
        hdr_font = self._font(9, True)
        hdr_h = hdr_font.metrics('linespace') + 6
        for tile in self._layout_level(view, 0, 0, w, h, 1):
            tw, th = tile['x1'] - tile['x0'], tile['y1'] - tile['y0']
            nested = (self.depth_var.get() == 2 and tile['kind'] == 'dir' and tw >= 90
                      and th >= hdr_h + 40 and (tile['n'].dirs or tile['n'].names))
            if nested:
                tile['group'] = True
                tile['color'] = self.t['group']
                self._draw_group(tile, hdr_font, hdr_h)
                self.tiles.append(tile)
                inner = self._layout_level(tile['n'], tile['x0'] + 1, tile['y0'] + hdr_h,
                                           tw - 2, th - hdr_h - 1, 2)
                for sub in inner:
                    self._draw_tile(sub, LABEL_SIZES_INNER)
                    self.tiles.append(sub)
                    if sub['cat'] is not None:
                        legend[sub['cat']] = legend.get(sub['cat'], 0) + sub['value']
                    has_others |= sub['kind'] == 'others'
            else:
                self._draw_tile(tile, LABEL_SIZES)
                self.tiles.append(tile)
                if tile['cat'] is not None:
                    legend[tile['cat']] = legend.get(tile['cat'], 0) + tile['value']
                has_others |= tile['kind'] == 'others'
        self._build_legend(legend, has_others)
        sel = self.tree.selection()
        if sel and sel[0] in self.items:
            self._highlight(*self.items[sel[0]])

    def _draw_group(self, tile, font, hdr_h):
        """A nested folder ("sector"): quiet background, name and size in a header strip."""
        c, t = self.canvas, self.t
        x0, y0, x1, y1 = tile['x0'] + 1, tile['y0'] + 1, tile['x1'] - 1, tile['y1'] - 1
        tile['rid'] = c.create_rectangle(x0, y0, x1, y1, fill=t['group'], outline=t['group'])
        size = fmt_size(tile['value'])
        avail = x1 - x0 - 12
        sw = font.measure(size)
        if sw + 40 <= avail:
            c.create_text(x1 - 6, y0 + hdr_h / 2, text=size, anchor='e', font=self._font(9, False),
                          fill=t['dim'])
            avail -= sw + 10
        name = tile['n'].name
        if font.measure(name) > avail:
            name = self._ellipsize(name, font, avail) or ''
        c.create_text(x0 + 6, y0 + hdr_h / 2, text=name, anchor='w', font=font, fill=t['fg'])

    def _draw_tile(self, tile, sizes):
        c = self.canvas
        x0, y0 = tile['x0'] + 1, tile['y0'] + 1           # 2 px gutter between tiles
        x1, y1 = max(x0 + 1, tile['x1'] - 1), max(y0 + 1, tile['y1'] - 1)
        color = tile['color']
        tile['rid'] = c.create_rectangle(x0, y0, x1, y1, fill=color, outline=color)
        kind, n, i, v = tile['kind'], tile['n'], tile['i'], tile['value']
        if kind == 'dir':
            if x1 - x0 > 12 and y1 - y0 > 12:               # folder marker: band along the top
                c.create_rectangle(x0, y0, x1 + 1, y0 + 3, fill=shade(color, self.t['band']), width=0)
            name, subs = n.name, (f'{fmt_size(v)} · {n.file_count:,} files', fmt_size(v))
        elif kind == 'file':
            name, subs = n.names[i], (fmt_size(v),)
        else:
            name, subs = 'Others', (f'{tile["count"]:,} items · {fmt_size(v)}', fmt_size(v))
        fg = self.t['dim'] if kind == 'others' else text_on(color)
        self._draw_label(x0, y0, x1, y1, name, subs, fg, sizes)

    def _font(self, pt, bold):
        f = self._fonts.get((pt, bold))
        if f is None:
            fam = self.semi if bold else self.ui_family
            weight = 'bold' if bold and self.semi == self.ui_family else 'normal'
            f = self._fonts[(pt, bold)] = tkfont.Font(family=fam, size=pt, weight=weight)
        return f

    def _draw_label(self, x0, y0, x1, y1, name, subs, fg, sizes=LABEL_SIZES):
        """Centered name + size line. Picks the largest font that fits; never overflows."""
        w, h = x1 - x0 - 10, y1 - y0 - 6
        if w < 24 or h < 11:
            return                                        # too small: no label
        choice = None
        for pt in sizes:
            nf, sf = self._font(pt, True), self._font(max(8, round(pt * 0.75)), False)
            hn, hs = nf.metrics('linespace'), sf.metrics('linespace')
            if hn > h or nf.measure(name) > w:
                continue
            sub = next((s for s in subs if sf.measure(s) <= w), None)
            if sub and hn + hs <= h:
                choice = (nf, name, sf, sub)
                break
            if choice is None:
                choice = (nf, name, None, None)            # one line fits; keep looking for two
        if choice is None:                                 # name too long even at smallest size
            nf = self._font(sizes[-1], True)
            if nf.metrics('linespace') > h:
                return
            text = self._ellipsize(name, nf, w)
            if text is None:
                return
            sf = self._font(8, False)
            sub = next((s for s in subs if sf.measure(s) <= w), None)
            fits = sub and nf.metrics('linespace') + sf.metrics('linespace') <= h
            choice = (nf, text, sf if fits else None, sub if fits else None)
        nf, text, sf, sub = choice
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if sub:
            hn, hs = nf.metrics('linespace'), sf.metrics('linespace')
            self.canvas.create_text(cx, cy - hs / 2, text=text, font=nf, fill=fg)
            self.canvas.create_text(cx, cy + hn / 2, text=sub, font=sf, fill=fg)
        else:
            self.canvas.create_text(cx, cy, text=text, font=nf, fill=fg)

    @staticmethod
    def _ellipsize(text, font, width):
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + '…') <= width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + '…' if lo >= 3 else None

    def _color_swatch(self, color):
        key = 'c' + color
        img = self.swatches.get(key)
        if img is None:
            img = self.swatches[key] = tk.PhotoImage(width=10, height=10)
            img.put(color, to=(0, 0, 10, 10))
        return img

    def _build_legend(self, cats, others):
        for w in self.legend.winfo_children():
            w.destroy()
        for cat in sorted(cats, key=cats.get, reverse=True):
            ttk.Label(self.legend, text=' ' + CATEGORIES[cat], compound='left', style='Legend.TLabel',
                      image=self._color_swatch(self._tile_color(cat))).pack(side='left')
        if others:
            ttk.Label(self.legend, text=' Others', compound='left', style='Legend.TLabel',
                      image=self._color_swatch(self.t['others'])).pack(side='left')
        if cats:
            ttk.Label(self.legend, text='Top band = folder · double-click to open',
                      style='Legend.TLabel').pack(side='right')

    def _highlight(self, n, i):
        """Outline the deepest tile that contains the item selected in the tree."""
        c = self.canvas
        c.delete('hl')
        if self.view is None or n is None:
            return
        is_file = i not in (None, -1)
        anc, d = set(), (n if is_file else n.parent)      # folders that contain the selection
        while d is not None:
            anc.add(id(d))
            d = d.parent
        if id(self.view) not in anc and not (not is_file and n is self.view):
            return
        best, best_rank = None, None
        for t in self.tiles:
            if t['kind'] == 'file':
                ok = is_file and t['n'] is n and t['i'] == i
            elif t['kind'] == 'dir':
                ok = id(t['n']) in anc or (not is_file and t['n'] is n)
            else:                                          # Others of a folder holding the item
                ok = id(t['n']) in anc and not (not is_file and t['n'] is n)
            if ok:
                rank = (t['level'], t['kind'] != 'others')
                if best_rank is None or rank > best_rank:
                    best, best_rank = t, rank
        if best is not None and not (best['kind'] == 'dir' and best['n'] is self.view):
            c.create_rectangle(best['x0'] + 1, best['y0'] + 1, best['x1'] - 1, best['y1'] - 1,
                               outline=self.t['sel'], width=2, tags='hl')

    def _tile_at(self, x, y):
        for k in range(len(self.tiles) - 1, -1, -1):       # nested tiles were drawn last
            t = self.tiles[k]
            if t['x0'] <= x < t['x1'] and t['y0'] <= y < t['y1']:
                return k
        return None

    def _set_hover(self, k):
        if k == self.hover:
            return
        c = self.canvas
        if self.hover is not None and self.hover < len(self.tiles):
            old = self.tiles[self.hover]
            c.itemconfigure(old['rid'], fill=old['color'], outline=old['color'])
        c.delete('hover')
        self.hover = k
        if k is None:
            self.tip.withdraw()
            return
        t = self.tiles[k]
        lit = mix(t['color'], self.t['hover'], 0.10)        # subtle tint toward fg
        c.itemconfigure(t['rid'], fill=lit, outline=lit)
        c.create_rectangle(t['x0'] + 1, t['y0'] + 1, t['x1'] - 1, t['y1'] - 1,
                           outline=mix(t['color'], self.t['hover'], 0.55), width=1, tags='hover')
        c.tag_raise('hl')
        self._fill_tip(t)

    def _fill_tip(self, t):
        """Tooltip: bold title, dim path, then aligned key / value rows."""
        th = self.t
        for w in self.tip_frame.winfo_children():
            w.destroy()
        v, n, i, kind = t['value'], t['n'], t['i'], t['kind']
        view_total = self._value(self.view, None)
        if kind == 'dir':
            title, path = n.name, n.path()
            rows = [('Type', f'Folder · mostly {CATEGORIES[t["cat"]]}'),
                    ('Size', fmt_size(n.size)), ('Allocated', fmt_size(n.alloc)),
                    ('Contents', f'{n.file_count:,} files · {n.dir_count:,} folders')]
        elif kind == 'file':
            title, path = n.names[i], n.file_path(i)
            rows = [('Type', f'File · {CATEGORIES[t["cat"]]}'),
                    ('Size', fmt_size(n.sizes[i])), ('Allocated', fmt_size(n.allocs[i]))]
        else:
            title, path = f'Others · {t["count"]:,} smaller items', n.path()
            rows = [(self.metric_var.get(), fmt_size(v)), ('Contents', f'{t["files"]:,} files')]
        if view_total:
            rows.insert(3 if kind != 'others' else 1, ('Share', f'{v / view_total * 100:.1f} % of {self.view.name}'))
        if t['level'] == 2 and kind != 'others':
            pt = self._value(t['parent'], None)
            if pt:
                rows.insert(4, ('In folder', f'{v / pt * 100:.1f} % of {t["parent"].name}'))
        tk.Label(self.tip_frame, text=title, font=self.f_title, bg=th['panel'], fg=th['strong'],
                 anchor='w', justify='left', wraplength=420).grid(row=0, column=0, columnspan=2, sticky='w')
        tk.Label(self.tip_frame, text=path, font=self.f_caption, bg=th['panel'], fg=th['dim'],
                 anchor='w', justify='left', wraplength=420).grid(row=1, column=0, columnspan=2,
                                                                 sticky='w', pady=(1, 6))
        for r, (key, val) in enumerate(rows, start=2):
            tk.Label(self.tip_frame, text=key, bg=th['panel'], fg=th['dim'], anchor='w').grid(
                row=r, column=0, sticky='w', padx=(0, 14))
            tk.Label(self.tip_frame, text=val, bg=th['panel'], fg=th['fg'], anchor='w').grid(
                row=r, column=1, sticky='w')

    def _describe(self, n, i):
        if i is None:
            return (f'{n.path()}  —  {fmt_size(n.size)} logical · {fmt_size(n.alloc)} allocated · '
                    f'{n.file_count:,} files · {n.dir_count:,} folders')
        if i == -1:
            return f'{n.path()}  —  many small items grouped together'
        return f'{n.file_path(i)}  —  {fmt_size(n.sizes[i])} logical · {fmt_size(n.allocs[i])} allocated'

    def _on_tm_motion(self, event):
        k = self._tile_at(event.x, event.y)
        self._set_hover(k)
        if k is None:
            return
        t = self.tiles[k]
        self.status_var.set(self._describe(t['n'], -1 if t['kind'] == 'others' else t['i']))
        self.tip.update_idletasks()
        tw, th = self.tip.winfo_reqwidth(), self.tip.winfo_reqheight()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = event.x_root + 16 if event.x_root + 16 + tw < sw else event.x_root - tw - 12
        y = event.y_root + 18 if event.y_root + 18 + th < sh else event.y_root - th - 12
        self.tip.geometry(f'+{int(x)}+{int(y)}')
        if self.tip.state() == 'withdrawn':
            self.tip.deiconify()
            self.tip.attributes('-topmost', True)

    def _tm_hit(self, event):
        k = self._tile_at(event.x, event.y)
        if k is None:
            return None
        t = self.tiles[k]
        return t['n'], (-1 if t['kind'] == 'others' else t['i'])

    def _on_tm_click(self, event):
        hit = self._tm_hit(event)
        if hit:
            self.reveal(*hit)

    def _on_tm_double(self, event):
        k = self._tile_at(event.x, event.y)
        if k is None:
            return
        t = self.tiles[k]
        if t['kind'] == 'dir':
            self.zoom(t['n'])
        elif t['level'] == 2:              # a file / Others inside a nested folder: open that folder
            self.zoom(t['parent'])

    def _on_tm_menu(self, event):
        hit = self._tm_hit(event)
        if hit:
            n, i = hit
            self._popup(event, self._item_path(n, i), n if i is None else None)

    # ------------------------------------------------------------------ duplicates / export
    def find_dups(self):
        if self.tree_root is None or (self.dup_cancel and not self.dup_cancel.is_set()):
            return
        num, unit = self.dup_min.get().split()
        min_size = int(num) * {'KB': 1024, 'MB': 1024 ** 2}[unit]
        self.dup.delete(*self.dup.get_children())
        cancel = self.dup_cancel = threading.Event()
        state = {'progress': (0, 0), 'groups': None}
        root = self.tree_root

        def work():
            state['groups'] = sc.find_duplicates(
                root, min_size, cancel, lambda d, t: state.__setitem__('progress', (d, t)))

        th = threading.Thread(target=work, daemon=True)
        th.start()
        self.dup_btn.configure(state='disabled')
        self.dup_stop.configure(state='normal')

        def poll():
            if th.is_alive():
                d, t = state['progress']
                self.dup_var.set(f'Hashing candidates… {d:,} / {t:,}')
                self.root.after(150, poll)
                return
            self.dup_btn.configure(state='normal' if self.tree_root else 'disabled')
            self.dup_stop.configure(state='disabled')
            groups = state['groups'] or []
            wasted = sum(s * (len(p) - 1) for s, p in groups)
            note = ' (stopped early)' if cancel.is_set() else ''
            self.dup_var.set(f'{len(groups):,} duplicate groups, {fmt_size(wasted)} wasted{note}')
            self.dup_cancel = None
            if root is not self.tree_root:
                return
            for gi, (size, paths) in enumerate(groups[:2000]):
                g = self.dup.insert('', 'end', iid=f'g{gi}', text=f'{len(paths)} copies',
                                    values=(fmt_size(size), fmt_size(size * (len(paths) - 1))))
                for pi, p in enumerate(paths):
                    self.dup.insert(g, 'end', iid=f'g{gi}:{pi}', text=p, values=('', ''))

        poll()

    def _dup_path(self):
        sel = self.dup.selection()
        return self.dup.item(sel[0], 'text') if sel and ':' in sel[0] else None

    def cancel_dups(self):
        if self.dup_cancel:
            self.dup_cancel.set()

    def export_csv(self):
        if self.tree_root is None:
            return
        out = filedialog.asksaveasfilename(defaultextension='.csv', filetypes=[('CSV', '*.csv')],
                                           initialfile='disklens_report.csv')
        if not out:
            return
        root = self.tree_root
        done = {}

        def work():
            try:
                sc.write_csv(root, out)
            except OSError as e:
                done['err'] = e
            done['ok'] = True

        threading.Thread(target=work, daemon=True).start()
        self.status_var.set('Exporting CSV…')

        def poll():
            if 'ok' not in done:
                self.root.after(150, poll)
            elif 'err' in done:
                messagebox.showerror('DiskLens', f'Export failed:\n{done["err"]}')
            else:
                self.status_var.set(f'Exported {out}')

        poll()


# Next to this module, so it also resolves inside the PyInstaller bundle.
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets', 'disklens.ico')


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        # Own taskbar identity, so Windows shows DiskLens' icon instead of python's.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('DiskLens.App')
    except Exception:
        pass
    root = tk.Tk()
    if os.path.exists(ICON_PATH):
        try:
            root.iconbitmap(default=ICON_PATH)   # window, taskbar and dialogs
        except tk.TclError:
            pass
    App(root, sys.argv[1] if len(sys.argv) > 1 else None)
    root.mainloop()


if __name__ == '__main__':
    main()
