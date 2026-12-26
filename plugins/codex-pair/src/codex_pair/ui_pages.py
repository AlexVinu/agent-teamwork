"""Single-window Tk navigation. Only the visible page can receive input."""

import tkinter as tk
from tkinter import ttk

from .language import tr


class Navigator:
    def __init__(self, window):
        self.window = window
        window.navigation = self
        self.main = ttk.Frame(window)
        self.main.pack(fill="both", expand=True)
        self.stack = []
        window.bind("<Escape>", self.back, add="+")
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            window.bind(event, self.wheel, add="+")
        window.bind("<FocusIn>", self.reveal, add="+")
        for event in ("<Map>", "<Unmap>", "<Configure>"):
            window.bind(event, self.layout, add="+")

    def layout(self, event):
        page = self.current
        if page and str(event.widget).startswith(str(page) + ".") and not page.pending:
            page.pending = self.window.after_idle(page.reflow)

    @property
    def current(self):
        return self.stack[-1] if self.stack else None

    def back(self, event=None):
        if self.current:
            self.current.on_back()
            return "break"

    def push(self, page):
        page.previous = self.window.focus_get()
        (self.current.shell if self.current else self.main).pack_forget()
        self.stack.append(page)
        page.shell.pack(fill="both", expand=True)
        page.focus_set()

    def pop(self, page):
        if page not in self.stack:
            return
        if not self.main.winfo_exists():
            # Tk destroys sibling frames in creation order when the root closes.
            self.stack.remove(page)
            return
        while self.stack[-1] is not page:
            self.current.destroy()
        self.stack.pop()
        page.shell.destroy()
        frame = self.current.shell if self.current else self.main
        frame.pack(fill="both", expand=True)
        if page.previous and page.previous.winfo_exists():
            page.previous.focus_set()
        else:
            frame.focus_set()

    def wheel(self, event):
        page = self.current
        if not page or not isinstance(event.widget, tk.Misc):
            return
        if event.widget.winfo_class() in ("Text", "Listbox", "Treeview", "TCombobox", "TSpinbox"):
            return
        if event.num in (4, 5):
            units = -3 if event.num == 4 else 3
        else:
            units = -max(-4, min(4, int(event.delta)))
        page.canvas.yview_scroll(units, "units")

    def reveal(self, event):
        page = self.current
        if not page or not isinstance(event.widget, tk.Misc) or not str(event.widget).startswith(str(page) + "."):
            return
        widget = event.widget
        canvas = page.canvas
        for axis, offset, length, available in (
            ("x", widget.winfo_rootx() - page.winfo_rootx(), widget.winfo_width(), canvas.winfo_width()),
            ("y", widget.winfo_rooty() - page.winfo_rooty(), widget.winfo_height(), canvas.winfo_height()),
        ):
            if available <= 1 or length >= available:
                continue
            start = canvas.canvasx(0) if axis == "x" else canvas.canvasy(0)
            if offset < start or offset + length > start + available:
                position = offset - 8 if offset < start else offset + length + 8 - available
                total = page.winfo_width() if axis == "x" else page.winfo_height()
                (canvas.xview_moveto if axis == "x" else canvas.yview_moveto)(max(0, position) / max(1, total))


def current(window):
    return window.winfo_toplevel().navigation.current


class Page(ttk.Frame):
    """Existing forms can freely use pack or grid. Navigation always stays above the scroll area."""

    def __init__(self, parent, title=""):
        self.nav = parent.winfo_toplevel().navigation
        self.shell = ttk.Frame(self.nav.window)
        bar = ttk.Frame(self.shell, padding=(18, 10), style="Surface.TFrame")
        bar.pack(fill="x")
        ttk.Button(bar, text=tr("Назад"), command=self.nav.back, style="Quiet.TButton").pack(side="left")
        self.heading = ttk.Label(bar, style="Heading.TLabel")
        self.heading.pack(side="left", padx=16, fill="x", expand=True)
        self.title(title)
        ttk.Separator(self.shell).pack(fill="x")
        content = ttk.Frame(self.shell)
        content.pack(fill="both", expand=True)
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(content, highlightthickness=0, borderwidth=0, yscrollincrement=18,
                                background=ttk.Style(parent).lookup("TFrame", "background"))
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vertical = ttk.Scrollbar(content, orient="vertical", command=self.canvas.yview)
        self.horizontal = ttk.Scrollbar(content, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vertical.set, xscrollcommand=self.horizontal.set)
        super().__init__(self.canvas)
        self.slot = self.canvas.create_window(0, 0, anchor="nw", window=self)
        self.pending = None
        self.canvas.bind("<Configure>", self.resize)
        self.bind("<Configure>", self.resize)
        self.on_back = self.destroy
        self.nav.push(self)

    def title(self, value=None):
        if value is not None:
            self.heading.configure(text=value)
        return self.heading.cget("text")

    def reflow(self):
        self.pending = None
        if self.nav.current is self:
            self.resize()

    def resize(self, _event=None):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width <= 1 or height <= 1:
            return
        w = max(self.winfo_reqwidth(), min(width, 880))
        h = max(self.winfo_reqheight(), height)
        self.canvas.coords(self.slot, max(0, (width - w) // 2), 0)
        self.canvas.itemconfigure(self.slot, width=w, height=h)
        self.canvas.configure(scrollregion=(0, 0, max(w, width), h))
        for bar, needed, row, col, sticky in (
            (self.vertical, h > height, 0, 1, "ns"), (self.horizontal, w > width, 1, 0, "ew")
        ):
            if needed and not bar.winfo_manager():
                bar.grid(row=row, column=col, sticky=sticky)
            elif not needed and bar.winfo_manager():
                bar.grid_remove()

    def destroy(self):
        # Destroy the content once. Its outer shell is a sibling of the previous view.
        if self not in self.nav.stack:
            return
        if self.pending:
            self.nav.window.after_cancel(self.pending)
            self.pending = None
        super().destroy()
        self.nav.pop(self)


def _question(title, message, parent, *, choices=(), ask=None, initialvalue=None, show=None,
              minvalue=None, maxvalue=None):
    """Synchronous decisions stay local to the same window and default to no consent."""
    box = Page(parent, title)
    panel = ttk.Frame(box, padding=(28, 22))
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text=message, justify="left", wraplength=660).pack(fill="x", pady=(0, 14))
    answer = []
    line = None
    if ask:
        line = ttk.Entry(panel, show=show or "")
        if initialvalue is not None:
            line.insert(0, str(initialvalue))
            line.selection_range(0, "end")
        line.pack(fill="x", pady=(2, 8))
        error = ttk.Label(panel, style="Warning.TLabel")
        error.pack(fill="x")
    bar = ttk.Frame(panel)
    bar.pack(fill="x", pady=(12, 0))

    def finish(value):
        if line is not None and value:
            value = line.get()
            if ask is int:
                try:
                    value = int(value)
                    if minvalue is not None and value < minvalue or maxvalue is not None and value > maxvalue:
                        raise ValueError
                except ValueError:
                    error.configure(text=tr("Введите целое число в указанном диапазоне."))
                    return
        answer.append(value)
        box.destroy()

    for label, value in choices:
        btn = ttk.Button(bar, text=tr(label), command=lambda v=value: finish(v),
                         style="Primary.TButton" if value else "TButton")
        btn.pack(side="right" if value else "left", padx=4)
    if line is not None:
        line.focus_set()
        line.bind("<Return>", lambda _: finish(True))
    parent.wait_window(box)
    return answer[0] if answer else None


def askyesno(title, message, *, parent, default="no"):
    return _question(title, message, parent, choices=(("Нет", False), ("Да", True))) is True


def askyesnocancel(title, message, *, parent):
    return _question(title, message, parent, choices=(("Отмена", None), ("Нет", False), ("Да", True)))


def askinteger(title, prompt, *, parent, **options):
    return _question(title, prompt, parent, choices=(("Отмена", None), ("Продолжить", True)), ask=int, **options)


def askstring(title, prompt, *, parent, **options):
    return _question(title, prompt, parent, choices=(("Отмена", None), ("Продолжить", True)), ask=str, **options)


def showinfo(title, message, *, parent):
    return _question(title, message, parent, choices=(("Закрыть", True),))


def showerror(title, message, *, parent):
    showinfo(title, message, parent=parent)


def showwarning(title, message, *, parent):
    showinfo(title, message, parent=parent)
