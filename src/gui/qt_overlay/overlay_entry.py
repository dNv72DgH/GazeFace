# First code of the overlay process (`GazeFace.exe --qt-overlay`): decides
# which version runs. light_overlay draws with the CPU into windows no
# larger than needed; overlay_main is the older Qt Quick one, used when
# asked for (app setting "overlay_backend") or when the light one cannot
# work on a machine (OverlayClient then starts it with QML_ARG).
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

QML_ARG = "--overlay-qml"


def _own_stderr():
    """A process started through the shell has no stderr from its parent:
    write to the file OverlayClient gives the others."""
    try:
        import faulthandler
        f = open(os.path.join(os.environ.get("TEMP", "."),
                              "GazeFace_overlay_stderr.log"),
                 "a", encoding="utf-8", errors="replace", buffering=1)
        sys.stderr = f
        faulthandler.enable(f)
    except Exception:
        pass


def main():
    from src.gui.qt_overlay import overlay_common as common
    if common.pipe_name():
        _own_stderr()
    if QML_ARG in sys.argv:
        from src.gui.qt_overlay.overlay_main import main as run
        return run()
    # Before the slow imports: with a pipe, the main app waits for this.
    stream = common.command_stream()
    if stream is None:
        return 1
    from src.gui.qt_overlay.light_overlay import main as run
    return run(stream)


if __name__ == "__main__":
    sys.exit(main())
