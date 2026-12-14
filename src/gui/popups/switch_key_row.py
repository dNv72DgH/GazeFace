"""The "Shortcut key (external switch)" row of an action's options.

A tick turns the key on; the key and "Assign" sit on a second line
below it (2026-12-14 "メニューレイアウトが崩れる 改行して ... 2段目に").
"Assign" opens the same key scan dialog the key macros use, which has
the "Default" button that puts the default key back (src/switch_keys.py
has the rest). Shared by the action options popup and the gaze tools' options
(launcher / clipboard / task switcher).
"""
import tkinter as tk

import customtkinter

from src.i18n import t


def build_switch_key_row(parent, master, action_id, padx=20, pady=(16, 4)):
    """Pack the row into `parent`. `master`: the widget the key scan
    dialog hangs off."""
    from src import switch_keys
    if action_id not in switch_keys.DEFAULT_KEYS:
        return None
    box = customtkinter.CTkFrame(parent, fg_color="transparent")
    box.pack(padx=padx, pady=pady, anchor="w", fill="x")
    cur = switch_keys.settings()[action_id]

    row = customtkinter.CTkFrame(box, fg_color="transparent")
    row.pack(anchor="w")
    on_var = tk.BooleanVar(value=cur["on"])
    row2 = customtkinter.CTkFrame(box, fg_color="transparent")
    row2.pack(anchor="w", padx=(30, 0), pady=(4, 0))
    keys_lbl = customtkinter.CTkLabel(row2, text="", anchor="w")
    keys_lbl.cget("font").configure(size=14, weight="bold")

    def show():
        try:
            if not keys_lbl.winfo_exists():
                return
        except Exception:
            return
        keys = switch_keys.settings()[action_id]["keys"]
        keys_lbl.configure(text=switch_keys.keys_label(keys))

    def toggle():
        switch_keys.save(action_id, on=on_var.get())
        show()

    def assign():
        from src.gui.popups.launcher_options_popup import KeyScanDialog

        def done(combo):
            switch_keys.save(action_id, keys=combo)
            show()
        KeyScanDialog(master).open(
            done, hotkey=True,
            initial=switch_keys.settings()[action_id]["keys"],
            default=list(switch_keys.DEFAULT_KEYS[action_id]))

    customtkinter.CTkCheckBox(
        row, text=t("Shortcut key (external switch)"), variable=on_var,
        onvalue=True, offvalue=False, command=toggle).pack(side="left")
    keys_lbl.pack(side="left", padx=(0, 12))
    customtkinter.CTkButton(row2, text=t("Assign"), width=80,
                            command=assign).pack(side="left")
    show()
    return box
