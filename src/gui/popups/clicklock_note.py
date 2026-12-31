"""The ClickLock note: drags hold a mouse button, which Windows' ClickLock
may keep down, so turning it off is recommended. With a button that opens
the Windows mouse properties (Buttons tab, where ClickLock is).

Shown at the top of each click's Action options (CLICK_NOTE) and of the
launcher's item registration (DRAG_NOTE) (2026-12-21).
"""

import logging
import subprocess

import customtkinter

from src.i18n import t

logger = logging.getLogger("ClickLockNote")


DRAG_NOTE = ("* Turning Windows' ClickLock off is recommended when you use "
             "drags.")
CLICK_NOTE = ("Turning Windows' ClickLock off is recommended while you "
              "use this.")


def open_mouse_settings():
    try:
        subprocess.Popen(["control.exe", "main.cpl"])
    except Exception as e:
        logger.error("mouse settings not opened: %s", e)


def build_clicklock_note(parent, note=DRAG_NOTE, padx=20, pady=(12, 8)):
    row = customtkinter.CTkFrame(parent, fg_color="transparent")
    row.pack(padx=padx, pady=pady, anchor="w")
    customtkinter.CTkLabel(row, text=t(note), justify="left",
                           wraplength=560).pack(side="left")
    customtkinter.CTkButton(row, text=t("Open settings"), width=110,
                            command=open_mouse_settings).pack(
                                side="left", padx=(12, 0))
    return row
