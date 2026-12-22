"""Settings of a click's long-press mode (src/longpress.py), opened from
the click's Action options.

Layout (2026-12-20 request): real devices too or not, the function
switching interval, when the first click is sent, and the list of functions: 1 is the click itself, 2-20 are added from a picker (drag,
key macro, any function a gesture can be bound to), moved up / down,
edited and deleted.
"""

import logging
import os
import tkinter as tk

import customtkinter

import src.shape_list as shape_list
from src import longpress
from src.i18n import t

logger = logging.getLogger("LongPressPopup")


def _bold(master, text, pady=(16, 4)):
    lbl = customtkinter.CTkLabel(master=master, text=text)
    lbl.cget("font").configure(size=14, weight="bold")
    lbl.pack(padx=20, pady=pady, anchor="w")
    return lbl


class LongPressPanel:

    def __init__(self, master, button):
        self.master = master
        self.button = button
        self.body = None
        self._host = None

    # ---------------------------------------------------------------- #

    def open(self):
        from src.gui.panel_host import panel_host
        host = panel_host()
        if host is None:
            return
        self._host = host
        self.body = host.push("%s %s" % (longpress.click_name(self.button),
                                         t("Long-press mode")))
        body = self.body
        lp = longpress.settings(self.button)

        # Real mouse buttons too (off by default).
        self._dev_var = tk.BooleanVar(value=lp["devices"])
        customtkinter.CTkCheckBox(
            body, text=t("Use with real devices such as a mouse too"),
            variable=self._dev_var, onvalue=True, offvalue=False,
            command=lambda: longpress.save(
                self.button, devices=bool(self._dev_var.get()))).pack(
                    padx=20, pady=(12, 0), anchor="w")

        # Function switching interval (ms).
        _bold(body, t("Function switching interval (ms)"))
        irow = customtkinter.CTkFrame(body, fg_color="transparent")
        irow.pack(padx=20, anchor="w")
        lo, hi = longpress.INTERVAL_MIN_MS, longpress.INTERVAL_MAX_MS
        self._int_var = tk.StringVar(value=str(lp["interval_ms"]))
        self._int_drag = False
        self._int_slider = customtkinter.CTkSlider(
            irow, from_=lo, to=hi, width=240,
            number_of_steps=(hi - lo) // 100, command=self._on_int_drag)
        self._int_slider.bind(
            "<Button-1>", lambda _e: setattr(self, "_int_drag", True))
        self._int_slider.bind("<ButtonRelease-1>", self._on_int_release)
        self._int_slider.pack(side="left", padx=(0, 10))
        self._int_slider.set(lp["interval_ms"])
        self._int_entry = customtkinter.CTkEntry(
            irow, textvariable=self._int_var, width=80)
        self._int_entry.pack(side="left")
        self._int_trace = self._int_var.trace("w", self._on_int_entry)

        # When the first click is sent.
        from src.gui.help_icon import section_with_help
        section_with_help(body, t("First click"), "First click")
        frow = customtkinter.CTkFrame(body, fg_color="transparent")
        frow.pack(padx=20, anchor="w")
        self._first_var = tk.StringVar(value=lp["first"])
        for val, label in (("press", t("When turned on")),
                           ("release", t("When turned off"))):
            customtkinter.CTkRadioButton(
                frow, text=label, variable=self._first_var, value=val,
                command=lambda: longpress.save(
                    self.button, first=self._first_var.get())).pack(
                        side="left", padx=(0, 24))

        # Size of the function name beside the pointer (all clicks).
        from src.gui import pointer_label as pl
        _bold(body, t("Function name font size (px)"))
        srow = customtkinter.CTkFrame(body, fg_color="transparent")
        srow.pack(padx=20, anchor="w")
        self._fs_var = tk.StringVar(value=str(pl.font_px()))
        self._fs_slider = customtkinter.CTkSlider(
            srow, from_=pl.FONT_PX_MIN, to=pl.FONT_PX_MAX, width=240,
            number_of_steps=pl.FONT_PX_MAX - pl.FONT_PX_MIN,
            command=lambda v: self._fs_var.set(str(int(round(v)))))
        self._fs_slider.bind("<ButtonRelease-1>", lambda _e: self._fs_save(
            int(round(self._fs_slider.get()))))
        self._fs_slider.pack(side="left", padx=(0, 10))
        self._fs_slider.set(pl.font_px())
        self._fs_entry = customtkinter.CTkEntry(
            srow, textvariable=self._fs_var, width=80)
        self._fs_entry.pack(side="left")
        self._fs_entry.bind("<Return>", lambda _e: self._fs_typed())
        self._fs_entry.bind("<FocusOut>", lambda _e: self._fs_typed())

        # Functions.
        _bold(body, t("Functions to run"))
        self._list = customtkinter.CTkFrame(body, fg_color="transparent")
        self._list.pack(padx=20, anchor="w", fill="x")
        self._rebuild_list()

    # ---------------------------------------------------------------- #

    def _on_int_drag(self, value):
        self._int_drag = True
        try:
            self._int_var.trace_vdelete("w", self._int_trace)
        except Exception:
            pass
        self._int_var.set(str(int(round(value))))
        self._int_trace = self._int_var.trace("w", self._on_int_entry)
        self._int_entry.configure(fg_color="white")

    def _on_int_release(self, _e):
        self._int_drag = False
        longpress.save(self.button,
                       interval_ms=int(round(self._int_slider.get())))

    def _on_int_entry(self, *_a):
        try:
            v = int(self._int_var.get().strip())
        except ValueError:
            v = None
        if v is None or not (longpress.INTERVAL_MIN_MS <= v
                             <= longpress.INTERVAL_MAX_MS):
            self._int_entry.configure(fg_color="#ee9e9d")
            return
        self._int_entry.configure(fg_color="white")
        self._int_slider.set(v)
        if not self._int_drag:
            longpress.save(self.button, interval_ms=v)

    def _fs_typed(self):
        from src.gui import pointer_label as pl
        try:
            v = int(self._fs_var.get().strip())
        except ValueError:
            v = None
        if v is None or not pl.FONT_PX_MIN <= v <= pl.FONT_PX_MAX:
            self._fs_entry.configure(fg_color="#ee9e9d")
            return
        self._fs_entry.configure(fg_color="white")
        self._fs_slider.set(v)
        self._fs_save(v)

    @staticmethod
    def _fs_save(v):
        from src.config_manager import ConfigManager
        from src.gui import pointer_label as pl
        ConfigManager().set_temp_config(pl.FONT_KEY, int(v))
        ConfigManager().apply_config()

    # ---------------------------------------------------------------- #

    def _funcs(self):
        return list(longpress.settings(self.button)["funcs"])

    def _save_funcs(self, funcs):
        longpress.save(self.button, funcs=funcs)
        self._rebuild_list()

    def _rebuild_list(self):
        try:
            if not self._list.winfo_exists():
                return
        except Exception:
            return
        for w in self._list.winfo_children():
            w.destroy()
        funcs = self._funcs()

        def name_lbl(row, n, text):
            customtkinter.CTkLabel(row, text="%d." % n, width=32,
                                   anchor="e").pack(side="left")
            customtkinter.CTkLabel(row, text=text, width=230,
                                   anchor="w").pack(side="left", padx=(8, 8))

        row = customtkinter.CTkFrame(self._list, fg_color="transparent")
        row.pack(anchor="w", pady=3)
        name_lbl(row, 1, longpress.click_name(self.button))
        for i, spec in enumerate(funcs):
            row = customtkinter.CTkFrame(self._list, fg_color="transparent")
            row.pack(anchor="w", pady=3)
            name_lbl(row, i + 2, longpress.func_name(spec))
            for text, cmd, ok in (
                    ("▲", lambda j=i: self._move(j, -1), i > 0),
                    ("▼", lambda j=i: self._move(j, 1), i < len(funcs) - 1),
                    (t("Edit"), lambda j=i: self._edit(j), True),
                    (t("Delete"), lambda j=i: self._delete(j), True)):
                customtkinter.CTkButton(
                    row, text=text, width=44 if len(text) == 1 else 70,
                    state="normal" if ok else "disabled",
                    command=cmd).pack(side="left", padx=3)
        customtkinter.CTkButton(
            self._list, text=t("Add"), width=120,
            state=("normal" if len(funcs) < longpress.MAX_FUNCS - 1
                   else "disabled"),
            command=lambda: self._pick(None)).pack(anchor="w", pady=(10, 4))

    def _move(self, i, d):
        funcs = self._funcs()
        j = i + d
        if 0 <= i < len(funcs) and 0 <= j < len(funcs):
            funcs[i], funcs[j] = funcs[j], funcs[i]
            self._save_funcs(funcs)

    def _delete(self, i):
        funcs = self._funcs()
        if 0 <= i < len(funcs):
            del funcs[i]
            self._save_funcs(funcs)

    def _edit(self, i):
        funcs = self._funcs()
        if not 0 <= i < len(funcs):
            return
        if funcs[i].get("type") == "macro":
            MacroEditPanel(self.master).open(
                funcs[i], lambda spec: self._put(i, spec))
        else:
            self._pick(i)

    def _put(self, i, spec):
        """Store `spec` at index i (None = append)."""
        funcs = self._funcs()
        if i is None:
            if len(funcs) >= longpress.MAX_FUNCS - 1:
                return
            funcs.append(spec)
        elif 0 <= i < len(funcs):
            funcs[i] = spec
        else:
            return
        self._save_funcs(funcs)

    def _pick(self, i):
        FunctionPickPanel(self.master).open(
            lambda spec: self._put(i, spec))


class FunctionPickPanel:
    """Pick a long-press function: a drag, a key macro, or any function a
    gesture can be bound to."""

    def __init__(self, master):
        self.master = master
        self._host = None
        self.body = None

    def open(self, on_pick):
        from src.gui.panel_host import panel_host
        host = panel_host()
        if host is None:
            return
        self._host = host
        self.body = host.push(t("Choose a function"))
        self._on_pick = on_pick
        grid = customtkinter.CTkFrame(self.body, fg_color="transparent")
        grid.pack(padx=20, pady=(12, 8), anchor="w")
        items = [({"type": "drag", "button": b}, t(lbl))
                 for b, lbl in longpress.DRAG_LABELS.items()]
        items.append((None, t("Key macro")))
        items += [({"type": "action", "action": v[1]}, t(label))
                  for label, v in shape_list.available_actions.items()]
        for n, (spec, label) in enumerate(items):
            customtkinter.CTkButton(
                grid, text=label, width=260,
                command=lambda s=spec: self._choose(s)).grid(
                    row=n // 2, column=n % 2, padx=6, pady=5, sticky="w")

    def _choose(self, spec):
        cb = self._on_pick
        self.close()
        if spec is None:
            MacroEditPanel(self.master).open(
                {"type": "macro", "title": "", "steps": []}, cb)
        elif cb:
            cb(spec)

    def close(self):
        if self._host is not None and self.body is not None:
            self._host.pop(self.body)
        self.body = None


class MacroEditPanel:
    """Name and steps of a key macro function (the launcher's macro
    lines and step buttons)."""

    def __init__(self, master):
        self.master = master
        self._host = None
        self.body = None

    def open(self, spec, on_ok):
        from src.gui.panel_host import panel_host
        from src.gui.popups.launcher_options_popup import _macro_text
        host = panel_host()
        if host is None:
            return
        self._host = host
        self._on_ok = on_ok
        self.body = host.push(t("Key macro"))
        body = self.body
        _bold(body, t("Title"), pady=(12, 4))
        self.title_var = tk.StringVar(value=str(spec.get("title") or ""))
        customtkinter.CTkEntry(body, textvariable=self.title_var,
                               width=300).pack(padx=20, anchor="w")
        krow = customtkinter.CTkFrame(body, fg_color="transparent")
        krow.pack(padx=20, pady=(14, 4), anchor="w")
        self.box = customtkinter.CTkTextbox(krow, width=320, height=220)
        self.box.grid(row=0, column=0, sticky="nw")
        self.box.insert("1.0", _macro_text({"steps": spec.get("steps")}))
        bar = customtkinter.CTkFrame(krow, fg_color="transparent")
        bar.grid(row=0, column=1, sticky="n", padx=(10, 0))
        for label, cmd in (("⌨ " + t("Key"), self._ins_key),
                           (t("Mouse"), self._ins_mouse),
                           (t("Phone"), self._ins_phone),
                           (t("Text"), self._ins_text),
                           (t("File"), self._ins_file),
                           (t("Wait"), self._ins_wait)):
            customtkinter.CTkButton(bar, text=label, width=130,
                                    command=cmd).pack(pady=3, anchor="n")
        from src.gui.help_icon import HelpIcon
        HelpIcon(bar, "Key / mouse macro").pack(pady=(8, 0), anchor="n")
        customtkinter.CTkButton(body, text=t("OK"), width=100,
                                command=self._ok).pack(
                                    padx=20, pady=(14, 8), anchor="w")

    def _insert(self, line):
        cur = self.box.get("1.0", "end").strip("\n")
        self.box.delete("1.0", "end")
        self.box.insert("1.0", ((cur + "\n" + line) if cur else line) + "\n")

    def _ins_key(self):
        from src.gui.popups.launcher_options_popup import KeyScanDialog
        KeyScanDialog(self.master).open(
            lambda keys: self._insert("key " + "+".join(keys)))

    def _ins_mouse(self):
        from src.gui.popups.launcher_options_popup import MouseStepDialog
        MouseStepDialog(self.master).open(self._insert)

    def _ins_phone(self):
        from src.gui.popups.launcher_options_popup import PhoneStepDialog
        PhoneStepDialog(self.master).open(self._insert)

    def _ins_text(self):
        from src.gui.popups.launcher_options_popup import SmallInputDialog
        SmallInputDialog(self.master).open(
            t("Text to type"), lambda s: self._insert("text " + s))

    def _ins_wait(self):
        from src.gui.popups.launcher_options_popup import SmallInputDialog
        SmallInputDialog(self.master).open(
            t("Wait (ms)"), lambda s: self._insert("wait " + s),
            numeric=True, default="100")

    def _ins_file(self):
        from tkinter import filedialog
        try:
            parent = self.body.winfo_toplevel()
        except Exception:
            parent = None
        p = filedialog.askopenfilename(parent=parent)
        if p:
            self._insert('open "%s"' % os.path.normpath(p))

    def _ok(self):
        from src.gui.popups.launcher_options_popup import _parse_macro
        spec = {"type": "macro",
                "title": self.title_var.get().strip(),
                "steps": _parse_macro(self.box.get("1.0", "end"))}
        cb = self._on_ok
        if self._host is not None and self.body is not None:
            self._host.pop(self.body)
        self.body = None
        if cb:
            cb(spec)
