# Copyright 2023 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
import time
import tkinter

import customtkinter
import numpy as np
from PIL import Image, ImageTk

from src import camera_zoom
from src.camera_manager import CameraManager
from src.config_manager import ConfigManager
from src.gui.frames.safe_disposable_frame import SafeDisposableScrollableFrame
from src.gui.help_icon import HelpIcon
from src.i18n import t, ui_font

logger = logging.getLogger("PageSelectCamera")

CANVAS_WIDTH = 320
CANVAS_HEIGHT = 240

# Rate of the enlarged view (src/camera_zoom.py): steps of 0.1.
ZOOM_STEPS = round((camera_zoom.RATE_MAX - camera_zoom.RATE_MIN) * 10)
# Face mesh points at the top, bottom and sides of the face.
FACE_EDGES = (10, 152, 234, 454)

MAX_ROWS = 10
# The placeholder is also what shows for a moment at start-up and on a
# camera swap; only a placeholder that lasts this long means "no camera".
NO_CAMERA_AFTER_S = 2.5


class PageSelectCamera(SafeDisposableScrollableFrame):

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)

        # Single-column stack (title / preview / radio list) so the page
        # also fits when embedded in the Home page's half-width column.
        self.grid_rowconfigure(MAX_ROWS + 4, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # Top text
        top_label = customtkinter.CTkLabel(master=self, text=t("Camera"))
        top_label.cget("font").configure(size=24, weight="bold")
        top_label.grid(row=0,
                       column=0,
                       padx=20,
                       pady=(10, 2),
                       sticky="nw")
        # The Home page lines its Profiles heading up with this one.
        self.title_label = top_label

        # Empty radio buttons
        self.radio_var = tkinter.IntVar(value=0)
        self.prev_radio_value = None
        self.radios = []

        # Camera canvas (below the title, above the radio list)
        self.placeholder_im = Image.new(
            "RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0))
        self.placeholder_im = ImageTk.PhotoImage(self.placeholder_im)
        self.canvas = tkinter.Canvas(master=self,
                                     width=CANVAS_WIDTH,
                                     height=CANVAS_HEIGHT,
                                     bg="#000000")
        self.canvas.grid(row=1,
                         column=0,
                         padx=20,
                         pady=10,
                         sticky="nw")

        self._build_zoom()

        # Label
        self.label = customtkinter.CTkLabel(master=self,
                                            text=t("Select a Camera"))
        self.label.cget("font").configure(size=16, weight="bold")
        self.label.grid(row=3, column=0, padx=20, pady=(10, 4), sticky="nw")

        # Set first image. Until a frame arrives the canvas is plain black,
        # and a camera that never delivers gets a message instead (see
        # page_loop).
        self.canvas_im = self.canvas.create_image(0,
                                                  0,
                                                  image=self.placeholder_im,
                                                  anchor=tkinter.NW,
                                                  state="hidden")
        self.no_cam_txt = self.canvas.create_text(
            CANVAS_WIDTH // 2, CANVAS_HEIGHT // 2,
            text=t("Camera not found.\nIt is not connected, or another "
                   "app is using it."),
            fill="#FFFFFF", width=CANVAS_WIDTH - 20, justify="center",
            font=(ui_font("IBM Plex Sans JP"), 10, "bold"), state="hidden")
        # The enlarged part: a white line on a black one, to be seen on
        # any picture.
        self.zoom_box = [
            self.canvas.create_rectangle(0, 0, 0, 0, outline=color,
                                         width=width, state="hidden")
            for color, width in (("#000000", 4), ("#FFFFFF", 2))]
        self._placeholder_since = None
        self.new_photo = None
        self.latest_camera_list = []

    # --- enlarged view (src/camera_zoom.py) ----------------------------- #

    def _build_zoom(self):
        """Rate: slider and number. Place: a click or drag in the picture
        above, which shows the enlarged part as a frame."""
        self._zoom = (camera_zoom.RATE_MIN, 0.5, 0.5)   # as shown
        self._zoom_seen = None      # the setting it was read from
        self._zoom_drag = None      # what it was when a drag began
        self._zoom_setting = False  # the widgets are being written to

        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.grid(row=2, column=0, padx=20, pady=(0, 4), sticky="nw")
        head = customtkinter.CTkFrame(row, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="nw")
        label = customtkinter.CTkLabel(head, text=t("Zoom (x)"))
        label.cget("font").configure(size=16, weight="bold")
        label.pack(side="left")
        HelpIcon(head, "Zoom (x)").pack(side="left", padx=(8, 0))
        self.zoom_slider = customtkinter.CTkSlider(
            row, from_=camera_zoom.RATE_MIN, to=camera_zoom.RATE_MAX,
            number_of_steps=ZOOM_STEPS, width=240,
            command=self._zoom_slid)
        self.zoom_slider.grid(row=1, column=0, pady=(4, 4), sticky="w")
        self.zoom_slider.bind("<ButtonRelease-1>", self._zoom_slid_end,
                              add="+")
        self.zoom_var = tkinter.StringVar()
        self.zoom_entry = customtkinter.CTkEntry(
            row, textvariable=self.zoom_var, width=62)
        self.zoom_entry.grid(row=1, column=1, padx=(12, 0), sticky="w")
        self.zoom_var.trace_add("write", self._zoom_typed)

        self.canvas.bind("<Button-1>", self._place_begin)
        self.canvas.bind("<B1-Motion>", self._place_moved)
        self.canvas.bind("<ButtonRelease-1>", self._place_end)
        self._zoom_show()

    def _zoom_show(self, entry=True):
        """Write the rate shown to the slider and the number."""
        self._zoom_setting = True
        try:
            self.zoom_slider.set(self._zoom[0])
            if entry:
                self.zoom_var.set("%.1f" % self._zoom[0])
                self.zoom_entry.configure(fg_color="white")
        finally:
            self._zoom_setting = False

    def _zoom_load(self):
        """Take over the setting of the camera in use when it is another
        one, or was changed, since the last look."""
        if self._zoom_drag is not None:
            return
        seen = (camera_zoom.camera(), camera_zoom.version())
        if seen != self._zoom_seen:
            self._zoom_seen = seen
            zoom = camera_zoom.get()
            if zoom != self._zoom:
                self._zoom = zoom
                self._zoom_show()

    def _zoom_save(self):
        camera_zoom.put(*self._zoom)
        self._zoom_seen = None          # show what became of it

    @staticmethod
    def _face_box():
        """The face as it is now, in fractions of the picture, or None."""
        try:
            from src.detectors import FaceMesh
            points = FaceMesh().get_landmarks()
            if points is None:
                return None
            xy = [(points[i].x, points[i].y) for i in FACE_EDGES]
            return (min(p[0] for p in xy), min(p[1] for p in xy),
                    max(p[0] for p in xy), max(p[1] for p in xy))
        except Exception:
            return None

    def _zoom_rate(self, rate):
        """Another rate is chosen. The place stays, unless the face would
        be outside, or no place was chosen yet: then it is the face."""
        _rate, x, y = self._zoom_drag or self._zoom
        rate = camera_zoom.clamp_rate(rate)
        if rate >= camera_zoom.RATE_ON:
            face = self._face_box()
            if face is not None and (
                    not camera_zoom.known() or not camera_zoom.holds(
                        camera_zoom.window(rate, x, y), face,
                        camera_zoom.MARGIN_IN)):
                x = min(1.0, max(0.0, (face[0] + face[2]) / 2))
                y = min(1.0, max(0.0, (face[1] + face[3]) / 2))
        self._zoom = (rate, x, y)

    def _zoom_slid(self, value):
        """The slider is pressed or dragged: used when it is let go."""
        if self._zoom_drag is None:
            self._zoom_drag = self._zoom
        self._zoom_rate(round(float(value), 1))
        self._zoom_show()

    def _zoom_slid_end(self, _event):
        if self._zoom_drag is not None:
            self._zoom_drag = None
            self._zoom_save()

    def _zoom_typed(self, *_args):
        if self._zoom_setting:
            return
        try:
            rate = float(self.zoom_var.get().strip())
            ok = camera_zoom.RATE_MIN <= rate <= camera_zoom.RATE_MAX
        except ValueError:
            ok = False
        self.zoom_entry.configure(fg_color="white" if ok else "#ee9e9d")
        if ok:
            self._zoom_rate(round(rate, 1))
            self._zoom_show(entry=False)
            camera_zoom.put(*self._zoom)
            self._zoom_seen = (camera_zoom.camera(), camera_zoom.version())

    def _place_begin(self, event):
        if (self._zoom[0] < camera_zoom.RATE_ON
                or CameraManager().showing_placeholder()):
            return
        self._zoom_drag = self._zoom
        self._place_moved(event)

    def _place_moved(self, event):
        if self._zoom_drag is not None:
            self._zoom = (self._zoom[0],
                          min(1.0, max(0.0, event.x / CANVAS_WIDTH)),
                          min(1.0, max(0.0, event.y / CANVAS_HEIGHT)))

    def _place_end(self, event):
        if self._zoom_drag is not None:
            self._place_moved(event)
            self._zoom_drag = None
            self._zoom_save()

    def _show_picture(self):
        """The whole camera picture, the enlarged part framed and the rest
        darker."""
        self._zoom_load()
        picture = CameraManager().get_view()
        if picture is None:
            return
        image = Image.fromarray(picture)
        if image.size != (CANVAS_WIDTH, CANVAS_HEIGHT):
            image = image.resize((CANVAS_WIDTH, CANVAS_HEIGHT))
        state = "hidden"
        if self._zoom[0] >= camera_zoom.RATE_ON:
            x, y, w, h = camera_zoom.window(*self._zoom)
            x0, x1 = round(x * CANVAS_WIDTH), round((x + w) * CANVAS_WIDTH)
            y0, y1 = round(y * CANVAS_HEIGHT), round((y + h) * CANVAS_HEIGHT)
            full = np.asarray(image)
            dark = full // 2
            dark[y0:y1, x0:x1] = full[y0:y1, x0:x1]
            image = Image.fromarray(dark)
            for box in self.zoom_box:
                self.canvas.coords(box, max(x0, 2), max(y0, 2),
                                   min(x1, CANVAS_WIDTH - 2),
                                   min(y1, CANVAS_HEIGHT - 2))
            state = "normal"
        # Assign ref to avoid garbage collected
        self.new_photo = ImageTk.PhotoImage(image=image)
        self.canvas.itemconfig(self.canvas_im, image=self.new_photo,
                               state="normal")
        for box in self.zoom_box:
            self.canvas.itemconfig(box, state=state)

    # --- camera list ---------------------------------------------------- #

    def load_initial_config(self):
        """ Update radio buttons to match CameraManager
        """
        logger.info("Refresh radio buttons")
        for old_radio in self.radios:
            old_radio.destroy()

        new_camera_list = CameraManager().get_camera_list()
        logger.info(f"Get camera list {new_camera_list}")
        self.latest_camera_list = list(new_camera_list)
        radios = []
        for row_i, cam_id in enumerate(new_camera_list):

            radio = customtkinter.CTkRadioButton(master=self,
                                                 text="%s %s" % (
                                                     t("Camera"), cam_id),
                                                 command=self.radiobutton_event,
                                                 variable=self.radio_var,
                                                 value=cam_id)

            radio.grid(row=row_i + 4, column=0, padx=30, pady=8, sticky="w")
            radios.append(radio)

        # Set radio select
        target_id = ConfigManager().config["camera_id"]
        self.radios = radios
        for radio in self.radios:
            # By value, not by the (translated) label.
            if radio.cget("value") == target_id:
                radio.select()
                self.prev_radio_value = self.radio_var.get()
                logger.info(f"Set initial camera to {target_id}")
                break

    def radiobutton_event(self):
        # Open new camera.
        new_radio_value = self.radio_var.get()
        if new_radio_value == self.prev_radio_value:
            return
        logger.info(f"Change cameara: {new_radio_value}")
        CameraManager().pick_camera(new_radio_value)
        ConfigManager().set_temp_config("camera_id", new_radio_value)
        ConfigManager().apply_config()
        self.prev_radio_value = new_radio_value

    def page_loop(self):
        if self.is_destroyed:
            return

        if self.is_active:

            if CameraManager().showing_placeholder():
                now = time.monotonic()
                if self._placeholder_since is None:
                    self._placeholder_since = now
                no_cam = now - self._placeholder_since >= NO_CAMERA_AFTER_S
                self.canvas.itemconfig(self.canvas_im, state="hidden")
                for box in self.zoom_box:
                    self.canvas.itemconfig(box, state="hidden")
                self.canvas.itemconfig(
                    self.no_cam_txt,
                    state=("normal" if no_cam else "hidden"))
            else:
                self._placeholder_since = None
                self._show_picture()
                self.canvas.itemconfig(self.no_cam_txt, state="hidden")
            self.canvas.update()

            self.after(ConfigManager().config["tick_interval_ms"],
                       self.page_loop)

    def _cameras_poll(self):
        """Rebuild the radio list when the async camera enumeration adds
        cameras after we first painted. On startup the Home page enters
        within the first second, racing the enumeration thread (one
        blocking cv2 open per index) — without this the list would stay
        empty/incomplete until the user left and re-entered the page."""
        if self.is_destroyed or not self.is_active:
            return
        try:
            lst = list(CameraManager().get_camera_list())
            if lst != self.latest_camera_list:
                logger.info("Camera list changed %s -> %s — refreshing",
                            self.latest_camera_list, lst)
                self.load_initial_config()
        except Exception as e:
            logger.error("camera poll failed: %s", e)
        self.after(700, self._cameras_poll)

    def enter(self):
        super().enter()
        self._zoom_drag = None
        self.load_initial_config()
        self.after(1, self.page_loop)
        self.after(700, self._cameras_poll)

    def refresh_profile(self):
        self.load_initial_config()
        new_camera_id = ConfigManager().config["camera_id"]
        CameraManager().pick_camera(new_camera_id)
