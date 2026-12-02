"""Compatibility hooks for existing launchers and embedded analyzer windows."""

top_level = None
w = None
root = None


def init(top, gui, *args, **kwargs):
    global w, top_level, root
    w = gui
    top_level = root = top


def destroy_window():
    global top_level, w, root
    if top_level is not None and top_level.winfo_exists():
        top_level.destroy()
    top_level = w = root = None


if __name__ == "__main__":
    from ILEDMMP import vp_start_gui

    vp_start_gui()
