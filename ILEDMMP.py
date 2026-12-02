"""Desktop editor for reviewing Python source with static diagnostics."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
import codecs
import keyword
import os
from pathlib import Path
import tempfile
from time import perf_counter
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
import tokenize

from analyzer import analyze
import ILEDMMP_support


TITLE = "Python Logic Analyzer"
FILE_TYPES = (("Python files", "*.py *.pyw"), ("All files", "*"))
FILTERS = {"All severities": None, "Errors": "error", "Warnings": "warning", "Info": "info"}
SEVERITIES = {"error": "Error", "warning": "Warning", "info": "Info"}
EXAMPLE = """items = [10, 20]
print(items[2])

def ratio():
    unused = 5
    return 10 / 0
"""

BACKGROUND = "#EFF4FF"
PANEL = "#FFFFFF"
TEXT = "#182239"
MUTED = "#4C5D76"
BORDER = "#D6D9E7"
PRIMARY = "#4338CA"
PRIMARY_HOVER = "#3730A3"
SELECTED = "#E3DFFF"
SOFT = "#F8F9FF"
SEVERITY_COLORS = {"error": "#A71922", "warning": "#92400E", "info": "#325AA5"}
LINE_HIGHLIGHTS = {"error": "#FEF2F2", "warning": "#FFF7E5", "info": "#E5EEFF"}
TOKEN_COLORS = {
    "keyword": PRIMARY,
    "string": "#17664C",
    "number": "#92400E",
    "comment": "#53657C",
}


def read_source(path):
    data = path.read_bytes()
    encoding, _ = tokenize.detect_encoding(BytesIO(data).readline)
    source = data.decode(encoding)
    crlf = source.count("\r\n")
    endings = {"\r\n": crlf, "\n": source.count("\n") - crlf, "\r": source.count("\r") - crlf}
    newline = max(endings, key=endings.get) if any(endings.values()) else "\n"
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    return source, encoding, newline


def write_source(path, source, newline, keep_bom):
    first_lines = StringIO(source)
    header = (first_lines.readline() + first_lines.readline()).encode("utf-8")
    if keep_bom:
        header = codecs.BOM_UTF8 + header
    encoding, _ = tokenize.detect_encoding(BytesIO(header).readline)
    data = source.replace("\n", newline).encode(encoding)

    destination = path.resolve()
    old_mode = destination.stat().st_mode if os.name != "nt" and destination.exists() else None
    output = tempfile.NamedTemporaryFile(dir=destination.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(data)
        if old_mode is not None:
            temporary.chmod(old_mode)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return encoding


def inspect_source(source, filename):
    """Collect diagnostics and editor token positions on the worker thread."""
    started = perf_counter()
    findings = analyze(source, filename)
    tokens = defaultdict(list)
    if len(source) <= 200_000:
        try:
            for token in tokenize.generate_tokens(StringIO(source).readline):
                if token.type == tokenize.NAME and keyword.iskeyword(token.string):
                    tag = "keyword"
                elif token.type == tokenize.STRING or tokenize.tok_name[token.type].startswith("FSTRING"):
                    tag = "string"
                elif token.type == tokenize.NUMBER:
                    tag = "number"
                elif token.type == tokenize.COMMENT:
                    tag = "comment"
                else:
                    continue
                tokens[tag].extend((token.start, token.end))
        except (tokenize.TokenError, SyntaxError):
            pass
    return findings, tokens, perf_counter() - started


class Toplevel:
    def __init__(self, top):
        self.top = top
        self.path = None
        self.encoding = "utf-8"
        self.newline = "\n"
        self.indent_unit = "    "
        self.saved_source = ""
        self.dirty = False

        self.revision = 0
        self.pending = None
        self.poll_id = None
        self.debounce_id = None
        self.gutter_id = None
        self.sash_initialized = False
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.findings = None
        self.analysis_message = "Open a Python file or paste code to begin."
        self.visible_findings = {}

        self.document_label = tk.StringVar(master=top)
        self.live = tk.BooleanVar(master=top, value=True)
        self.filter = tk.StringVar(master=top, value="All severities")
        self.summary = tk.StringVar(master=top)
        self.detail_heading = tk.StringVar(master=top, value="Finding details")
        self.status = tk.StringVar(master=top, value="Ready")
        self.cursor = tk.StringVar(master=top, value="Ln 1, Col 1")

        self._configure_style()
        self._build()
        self._bind_commands()
        self._update_document_label()
        top.protocol("WM_DELETE_WINDOW", self.close)
        top.bind("<Destroy>", self._on_destroy, add="+")
        self.editor.focus_set()

    def _configure_style(self):
        top = self.top
        width = min(1160, top.winfo_screenwidth() - 40)
        height = min(720, top.winfo_screenheight() - 100)
        top.geometry(f"{width}x{height}")
        top.minsize(830, 500)
        top.configure(background=BACKGROUND)

        self.ui_font = font.nametofont("TkDefaultFont", root=top)
        self.code_font = font.nametofont("TkFixedFont", root=top).copy()
        self.code_font.configure(size=11)
        self.title_font = self.ui_font.copy()
        self.title_font.configure(size=17, weight="bold")
        self.heading_font = self.ui_font.copy()
        self.heading_font.configure(size=11, weight="bold")

        style = ttk.Style(top)
        style.theme_use("clam")
        style.configure(".", font=self.ui_font, foreground=TEXT, background=PANEL)
        style.configure("Workspace.TFrame", background=BACKGROUND)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Workspace.TLabel", background=BACKGROUND, foreground=MUTED)
        style.configure("Title.TLabel", font=self.title_font)
        style.configure("Heading.TLabel", font=self.heading_font)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TButton", background=PANEL, bordercolor=BORDER, padding=(12, 6))
        style.map("TButton", background=[("active", SOFT)], bordercolor=[("focus", PRIMARY)])
        style.configure(
            "Primary.TButton", foreground=PANEL, background=PRIMARY, bordercolor=PRIMARY,
            lightcolor=PRIMARY, darkcolor=PRIMARY, focuscolor=PANEL, padding=(15, 6)
        )
        style.map("Primary.TButton", background=[("active", PRIMARY_HOVER), ("pressed", PRIMARY_HOVER)])
        style.configure("TCheckbutton", background=PANEL, indicatorcolor=PANEL)
        style.map("TCheckbutton", indicatorcolor=[("selected", PRIMARY)])
        style.configure("TCombobox", padding=4, fieldbackground=PANEL, bordercolor=BORDER)
        style.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", TEXT)])
        style.configure("TPanedwindow", background=BACKGROUND)
        style.configure("Treeview", rowheight=self.ui_font.metrics("linespace") + 14, bordercolor=BORDER)
        style.configure("Treeview.Heading", background=SOFT, foreground=MUTED, padding=(6, 6))
        style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", TEXT)])
        style.configure("Vertical.TScrollbar", background=BORDER, troughcolor=SOFT, bordercolor=SOFT)
        style.configure("Horizontal.TScrollbar", background=BORDER, troughcolor=SOFT, bordercolor=SOFT)

    def _build(self):
        top = self.top
        top.columnconfigure(0, weight=1)
        top.rowconfigure(1, weight=1)

        menu = tk.Menu(top)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="New", accelerator="Ctrl+N", command=self.new)
        file_menu.add_command(label="Open…", accelerator="Ctrl+O", command=self.open)
        file_menu.add_command(label="Save", accelerator="Ctrl+S", command=self.save)
        file_menu.add_command(label="Save As…", accelerator="Ctrl+Shift+S", command=self.save_as)
        file_menu.add_separator()
        file_menu.add_command(label="Load Example", command=self.load_example)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menu.add_cascade(label="File", menu=file_menu)
        top.configure(menu=menu)

        toolbar = ttk.Frame(top, style="Panel.TFrame", padding=(20, 12))
        toolbar.grid(row=0, column=0, sticky="ew")
        toolbar.columnconfigure(0, weight=1)
        ttk.Label(toolbar, text=TITLE, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(toolbar, text="Open…", command=self.open).grid(row=0, column=1, padx=(12, 0))
        ttk.Button(toolbar, text="Save", command=self.save).grid(row=0, column=2, padx=(12, 0))
        ttk.Button(toolbar, text="Analyze", command=self.run_analysis, style="Primary.TButton").grid(
            row=0, column=3, padx=(12, 0)
        )

        self.panes = ttk.Panedwindow(top, orient="horizontal")
        self.panes.grid(row=1, column=0, sticky="nsew", padx=16, pady=(16, 0))
        self.panes.bind("<Configure>", self._limit_sash)
        self.panes.bind("<ButtonRelease-1>", self._limit_sash)
        self._build_editor()
        self._build_results()

        footer = ttk.Frame(top, style="Workspace.TFrame", padding=(20, 7))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.status, style="Workspace.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(footer, textvariable=self.cursor, style="Workspace.TLabel").grid(row=0, column=1, sticky="e")

    def _build_editor(self):
        panel = ttk.Frame(self.panes, style="Panel.TFrame")
        self.panes.add(panel, weight=5)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)

        header = ttk.Frame(panel, style="Panel.TFrame", padding=(14, 11))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, textvariable=self.document_label, style="Heading.TLabel", width=1).grid(
            row=0, column=0, sticky="ew", padx=(0, 8)
        )
        ttk.Checkbutton(header, text="Check as you type", variable=self.live, command=self._toggle_live).grid(
            row=0, column=1, sticky="e"
        )

        body = ttk.Frame(panel, style="Panel.TFrame")
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self.gutter = tk.Canvas(body, width=48, background=SOFT, borderwidth=0, highlightthickness=0)
        self.gutter.grid(row=0, column=0, sticky="ns")
        self.editor = tk.Text(
            body, width=1, height=1, font=self.code_font, undo=True, maxundo=300, wrap="none",
            padx=10, pady=8, spacing3=3, tabs=(self.code_font.measure("    "),), background=PANEL,
            foreground=TEXT, insertbackground=TEXT, selectbackground=SELECTED, selectforeground=TEXT,
            borderwidth=0, highlightthickness=1, highlightbackground=BORDER, highlightcolor=PRIMARY
        )
        self.editor.grid(row=0, column=1, sticky="nsew")
        vertical = ttk.Scrollbar(body, orient="vertical", command=self.editor.yview)
        vertical.grid(row=0, column=2, sticky="ns")
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=self.editor.xview)
        horizontal.grid(row=1, column=1, sticky="ew")

        def scroll(first, last):
            vertical.set(first, last)
            self._queue_gutter()

        self.editor.configure(yscrollcommand=scroll, xscrollcommand=horizontal.set)
        for tag, color in TOKEN_COLORS.items():
            self.editor.tag_configure(tag, foreground=color)
        self.editor.tag_configure("finding", background=SELECTED)
        self.editor.tag_raise("sel")
        self.editor.bind("<<Modified>>", self._editor_changed)
        self.editor.bind("<Configure>", self._queue_gutter)
        self.editor.bind("<KeyRelease>", self._update_cursor)
        self.editor.bind("<ButtonRelease-1>", self._update_cursor)
        self.editor.bind("<Tab>", self._indent)
        self.editor.bind("<Return>", self._newline)

    def _build_results(self):
        panel = ttk.Frame(self.panes, style="Panel.TFrame")
        self.panes.add(panel, weight=4)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)

        header = ttk.Frame(panel, style="Panel.TFrame", padding=(14, 11))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="Diagnostics", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.summary, style="Muted.TLabel", width=1).grid(
            row=0, column=1, sticky="ew", padx=8
        )
        severity_filter = ttk.Combobox(
            header, textvariable=self.filter, values=tuple(FILTERS), state="readonly", width=14
        )
        severity_filter.grid(row=0, column=2, sticky="e")
        severity_filter.bind("<<ComboboxSelected>>", self._render_findings)

        table = ttk.Frame(panel, style="Panel.TFrame")
        table.grid(row=2, column=0, sticky="nsew", padx=14)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.results = ttk.Treeview(table, columns=("level", "line", "finding"), show="headings", selectmode="browse")
        self.results.heading("level", text="Level", anchor="w")
        self.results.heading("line", text="Line", anchor="e")
        self.results.heading("finding", text="Finding", anchor="w")
        self.results.column("level", width=80, minwidth=65, stretch=False)
        self.results.column("line", width=51, minwidth=44, stretch=False, anchor="e")
        self.results.column("finding", width=205, minwidth=82)
        self.results.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.results.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.results.configure(yscrollcommand=scrollbar.set)
        for severity, color in SEVERITY_COLORS.items():
            self.results.tag_configure(severity, foreground=color)
        self.results.bind("<<TreeviewSelect>>", self._show_detail)
        self.results.bind("<Return>", self._jump_to_source)
        self.results.bind("<Double-1>", self._open_clicked_finding)

        details = ttk.Frame(panel, style="Panel.TFrame", padding=(14, 12, 14, 12))
        details.grid(row=3, column=0, sticky="ew")
        details.columnconfigure(0, weight=1)
        ttk.Label(details, textvariable=self.detail_heading, style="Heading.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.jump_button = ttk.Button(details, text="Go to source", command=self._jump_to_source, state="disabled")
        self.jump_button.grid(row=2, column=0, sticky="e", pady=(8, 0))
        self.detail = tk.Text(
            details, width=1, height=5, wrap="word", font=self.ui_font, padx=8, pady=6,
            borderwidth=0, highlightthickness=1, highlightbackground=BORDER, highlightcolor=PRIMARY,
            background=SOFT, foreground=TEXT, selectbackground=SELECTED, selectforeground=TEXT,
            state="disabled"
        )
        self.detail.grid(row=1, column=0, sticky="ew", pady=(7, 0))
        self.detail.tag_configure("suggestion", font=self.heading_font)
        detail_scrollbar = ttk.Scrollbar(details, orient="vertical", command=self.detail.yview, takefocus=False)
        detail_scrollbar.grid(row=1, column=1, sticky="ns", pady=(7, 0))
        self.detail.configure(yscrollcommand=detail_scrollbar.set)
        self._render_findings()

    def _bind_commands(self):
        for sequence, command in (
            ("<Control-n>", self.new),
            ("<Control-o>", self.open),
            ("<Control-s>", self.save),
            ("<Control-Shift-S>", self.save_as),
            ("<F5>", self.run_analysis),
            ("<Control-Return>", self.run_analysis),
            ("<Control-Tab>", self._switch_pane),
        ):
            self.top.bind(sequence, self._shortcut(command))
        self.editor.bind("<Control-Return>", self._shortcut(self.run_analysis))
        self.editor.bind("<Control-Tab>", self._shortcut(self._switch_pane))
        self.results.bind("<Control-Tab>", self._shortcut(self._switch_pane))

    @staticmethod
    def _shortcut(command):
        def invoke(_event):
            command()
            return "break"

        return invoke

    def _switch_pane(self):
        target = self.results if self.top.focus_get() == self.editor else self.editor
        target.focus_set()

    def _limit_sash(self, _event=None):
        width = self.panes.winfo_width()
        if width < 660:
            return
        position = self.panes.sashpos(0)
        if not self.sash_initialized:
            self.sash_initialized = True
            self.panes.sashpos(0, min(int(width * 0.55), width - 375))
            return
        bounded = min(max(position, 270), width - 375)
        if position != bounded:
            self.panes.sashpos(0, bounded)

    def _queue_gutter(self, _event=None):
        if self.gutter_id is None:
            self.gutter_id = self.top.after_idle(self._draw_gutter)

    def _draw_gutter(self):
        self.gutter_id = None
        self.gutter.delete("all")
        line = int(self.editor.index("@0,0").split(".")[0])
        last_line = int(self.editor.index("end-1c").split(".")[0])
        width = max(48, self.code_font.measure(str(last_line)) + 24)
        ascent = self.code_font.metrics("ascent")
        self.gutter.configure(width=width)
        current = self._selected_finding()
        while line <= last_line:
            visible = self.editor.dlineinfo(f"{line}.0")
            if visible is None:
                break
            _, y, _, height, baseline = visible
            color = MUTED
            if current and current.line == line:
                color = SEVERITY_COLORS[current.severity]
                self.gutter.create_rectangle(0, y, width, y + height, fill=LINE_HIGHLIGHTS[current.severity], width=0)
                self.gutter.create_rectangle(0, y, 3, y + height, fill=color, width=0)
            self.gutter.create_text(width - 12, y + baseline - ascent, text=str(line), anchor="ne",
                                    font=self.code_font, fill=color)
            line += 1

    def _update_cursor(self, _event=None):
        line, _ = self.editor.index("insert").split(".")
        column = len(self.editor.get(f"{line}.0", "insert")) + 1
        self.cursor.set(f"Ln {line}, Col {column}")

    def _indent(self, _event):
        prefix = self.editor.get("insert linestart", "insert")
        if not prefix.strip() and self.indent_unit == "\t":
            self._insert_at_cursor("\t")
        else:
            self._insert_at_cursor(" " * (4 - len(prefix.expandtabs(4)) % 4))
        return "break"

    def _newline(self, _event):
        prefix = self.editor.get("insert linestart", "insert")
        code = prefix.lstrip(" \t")
        indent = prefix[:len(prefix) - len(code)]
        if code.rstrip().endswith(":") and not code.startswith("#"):
            indent += "\t" if indent.startswith("\t") else self.indent_unit
        self._insert_at_cursor("\n" + indent)
        return "break"

    def _insert_at_cursor(self, text):
        if self.editor.tag_ranges("sel"):
            self.editor.delete("sel.first", "sel.last")
        self.editor.insert("insert", text)
        self.editor.see("insert")

    def _source(self):
        return self.editor.get("1.0", "end-1c")

    def _update_document_label(self):
        name = self.path.name if self.path else "Untitled.py"
        if self.dirty:
            name += " *"
        self.document_label.set(name)
        self.top.title(f"{name} — {TITLE}")

    def _editor_changed(self, _event=None):
        if not self.editor.edit_modified():
            return
        self.editor.edit_modified(False)
        dirty = self._source() != self.saved_source
        if dirty != self.dirty:
            self.dirty = dirty
            self._update_document_label()
        self._update_cursor()
        self._queue_gutter()
        self._invalidate_results()
        if self.live.get():
            self.debounce_id = self.top.after(350, self.run_analysis)

    def _invalidate_results(self):
        self.revision += 1
        self._cancel_debounce()
        self.status.set("Source changed")
        message = "Analyze the current source to see findings."
        if self.findings is not None or self.analysis_message != message:
            self.findings = None
            self.analysis_message = message
            self.summary.set("")
            self._render_findings()

    def _cancel_debounce(self):
        if self.debounce_id is not None:
            self.top.after_cancel(self.debounce_id)
            self.debounce_id = None

    def _toggle_live(self):
        if self.live.get():
            self.run_analysis()
        else:
            self._cancel_debounce()

    def run_analysis(self):
        self._cancel_debounce()
        source = self._source()
        if not source.strip():
            self.findings = None
            self.analysis_message = "Open a Python file or paste code to begin."
            self.summary.set("")
            self.status.set("Ready")
            self._render_findings()
            return
        if self.pending is not None:
            self.pending[1].cancel()
        filename = str(self.path) if self.path else "<editor>"
        self.status.set("Analyzing…")
        self.summary.set("Analyzing…")
        self.pending = self.revision, self.executor.submit(inspect_source, source, filename)
        if self.poll_id is None:
            self.poll_id = self.top.after(20, self._check_analysis)

    def _check_analysis(self):
        self.poll_id = None
        revision, future = self.pending
        if not future.done():
            self.poll_id = self.top.after(20, self._check_analysis)
            return
        self.pending = None
        if revision != self.revision:
            return
        try:
            self.findings, tokens, elapsed = future.result()
        except Exception as error:
            self.findings = None
            self.analysis_message = f"Analysis could not finish. {error}"
            self.status.set("Analysis failed")
            self.summary.set("")
        else:
            self._apply_highlights(tokens)
            count = len(self.findings)
            duration = "<1 ms" if elapsed < 0.001 else f"{elapsed * 1000:.0f} ms"
            noun = "finding" if count == 1 else "findings"
            self.status.set(f"Analysis complete · {count} {noun} · {duration}")
        self._render_findings()

    def _apply_highlights(self, tokens):
        for tag in TOKEN_COLORS:
            self.editor.tag_remove(tag, "1.0", "end")
        for tag, positions in tokens.items():
            indices = [self._source_index(line, column) for line, column in positions]
            if indices:
                self.editor.tag_add(tag, *indices)

    def _source_index(self, line, column):
        return f"{line}.0 + {max(0, column)} chars"

    def _render_findings(self, _event=None):
        selected = self._selected_finding()
        children = self.results.get_children()
        if children:
            self.results.delete(*children)
        self.visible_findings.clear()

        if self.findings is not None:
            counts = Counter(item.severity for item in self.findings)
            self.summary.set("  ·  ".join(
                f"{counts[level]} {label.lower()}{'s' if label != 'Info' and counts[level] != 1 else ''}"
                for level, label in SEVERITIES.items() if counts[level]
            ) or "No findings")
            filter_level = FILTERS[self.filter.get()]
            for finding in self.findings:
                if filter_level is not None and finding.severity != filter_level:
                    continue
                row = self.results.insert(
                    "", "end", values=(SEVERITIES[finding.severity], finding.line, finding.message),
                    tags=(finding.severity,)
                )
                self.visible_findings[row] = finding
        if self.visible_findings:
            row = next((row for row, item in self.visible_findings.items() if item == selected), None)
            row = row or next(iter(self.visible_findings))
            self.results.selection_set(row)
            self.results.focus(row)
            self.results.see(row)
        self._show_detail()

    def _selected_finding(self):
        selected = self.results.selection()
        return self.visible_findings.get(selected[0]) if selected else None

    def _show_detail(self, _event=None):
        finding = self._selected_finding()
        self.editor.tag_remove("finding", "1.0", "end")
        self._queue_gutter()
        if finding:
            self.detail_heading.set(f"{finding.code} · Line {finding.line}, col {finding.column}")
            content = finding.message
            line = f"{finding.line}.0"
            self.editor.tag_configure("finding", background=LINE_HIGHLIGHTS[finding.severity])
            self.editor.tag_add("finding", line, f"{line} lineend + 1 char")
        else:
            self.detail_heading.set("Finding details")
            if self.findings is None:
                content = self.analysis_message
            elif self.findings:
                content = "No findings match the selected severity."
            else:
                content = "No problems found by the current checks."
        self.jump_button.state(["!disabled" if finding else "disabled"])
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", content)
        if finding and finding.suggestion:
            self.detail.insert("end", "\n\nSuggestion\n", "suggestion", finding.suggestion, ())
        self.detail.configure(state="disabled")

    def _open_clicked_finding(self, event):
        row = self.results.identify_row(event.y)
        if row:
            self.results.selection_set(row)
            return self._jump_to_source()

    def _jump_to_source(self, _event=None):
        finding = self._selected_finding()
        if finding:
            position = self._source_index(finding.line, finding.column - 1)
            self.editor.mark_set("insert", position)
            self.editor.see(position)
            self.editor.focus_set()
            self._update_cursor()
        return "break"

    def _set_document(self, source="", path=None, encoding="utf-8", newline="\n", unsaved=False):
        self.path = path
        self.encoding = encoding
        self.newline = newline
        first_indented_line = next((line for line in source.split("\n") if line[:1] in (" ", "\t") and line.strip()), "")
        self.indent_unit = "\t" if first_indented_line.startswith("\t") else "    "
        self.saved_source = "" if unsaved else source
        self.dirty = unsaved
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", source)
        self.editor.edit_reset()
        self.editor.edit_modified(False)
        self.editor.mark_set("insert", "1.0")
        self.editor.see("1.0")
        self._update_document_label()
        self._update_cursor()
        self._queue_gutter()
        self._invalidate_results()
        self.editor.focus_set()
        self.run_analysis()

    def _confirm_discard(self):
        if self._source() == self.saved_source:
            return True
        save_first = messagebox.askyesnocancel(
            "Unsaved changes", "Save your changes before continuing?", parent=self.top
        )
        if save_first is None:
            return False
        return self.save() if save_first else True

    def new(self):
        if self._confirm_discard():
            self._set_document()

    def load_example(self):
        if self._confirm_discard():
            self._set_document(EXAMPLE, unsaved=True)

    def open(self):
        choice = filedialog.askopenfilename(parent=self.top, title="Open Python file", filetypes=FILE_TYPES)
        if choice:
            self.open_path(Path(choice))

    def open_path(self, path):
        path = Path(path).absolute()
        try:
            source, encoding, newline = read_source(path)
        except (OSError, UnicodeError, SyntaxError, LookupError) as error:
            messagebox.showerror("Could not open file", str(error), parent=self.top)
            return False
        if not self._confirm_discard():
            return False
        # A save from the confirmation dialog may have updated this same file.
        if path == self.path:
            try:
                source, encoding, newline = read_source(path)
            except (OSError, UnicodeError, SyntaxError, LookupError) as error:
                messagebox.showerror("Could not open file", str(error), parent=self.top)
                return False
        self._set_document(source, path, encoding, newline)
        return True

    def save(self):
        if self.path is None:
            return self.save_as()
        return self._save_to(self.path)

    def save_as(self):
        options = {"initialdir": self.path.parent, "initialfile": self.path.name} if self.path else {}
        choice = filedialog.asksaveasfilename(
            parent=self.top, title="Save Python file", filetypes=FILE_TYPES, defaultextension=".py", **options
        )
        return self._save_to(Path(choice)) if choice else False

    def _save_to(self, path):
        path = Path(path).absolute()
        source = self._source()
        if source == self.saved_source and path == self.path:
            self.status.set("No unsaved changes")
            return True
        try:
            self.encoding = write_source(path, source, self.newline, self.encoding == "utf-8-sig")
        except (OSError, UnicodeError, SyntaxError, LookupError, ValueError) as error:
            messagebox.showerror("Could not save file", str(error), parent=self.top)
            return False
        self.path = path
        self.saved_source = source
        self.dirty = False
        self._update_document_label()
        self.status.set("Saved")
        return True

    def close(self):
        if self._confirm_discard():
            self.top.destroy()

    def _on_destroy(self, event):
        if event.widget is self.top:
            self._cancel_debounce()
            for callback in (self.gutter_id, self.poll_id):
                if callback is not None:
                    self.top.after_cancel(callback)
            self.executor.shutdown(wait=False, cancel_futures=True)


w = None


def create_Toplevel(root, *args, **kwargs):
    """Open the analyzer as a child window of an existing Tk application."""
    global w
    w = tk.Toplevel(root)
    window = Toplevel(w)
    ILEDMMP_support.init(w, window, *args, **kwargs)
    return w, window


def destroy_Toplevel():
    global w
    if w is not None and w.winfo_exists():
        w.destroy()
    w = None


def vp_start_gui(path=None):
    root = tk.Tk()
    window = Toplevel(root)
    ILEDMMP_support.init(root, window)
    if path is not None:
        window.open_path(path)
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("path", type=Path, nargs="?", help="Python source file to open")
    vp_start_gui(parser.parse_args().path)
