"""The colours of the app. One theme is chosen before the windows are made; the waterfall's own colours can change at any time."""
import numpy as np

THEMES = {              # what each changes from the first one
    "Amber": dict(BG="#15171b", PANEL="#1c1f25", RAISED="#272b33", LINE="#343944", TEXT="#eceae4", DIM="#a0a5ae", AMBER="#ffb03a", CYAN="#6cc7dc"),
    "Blue": dict(BG="#12161d", PANEL="#19202a", RAISED="#232d3b", LINE="#32405a", AMBER="#6cb8ff"),
    "Green": dict(BG="#121814", PANEL="#19211c", RAISED="#243029", LINE="#33453b", AMBER="#74dd8e"),
    "Black & White": dict(BG="#000000", PANEL="#101010", RAISED="#262626", LINE="#4a4a4a", TEXT="#dadada", DIM="#a2a2a2", AMBER="#ffffff", CYAN="#c6c6c6"),
    "Sunlight": dict(BG="#000000", PANEL="#0c0d10", RAISED="#2a2f39", LINE="#6a7282", TEXT="#ffffff", DIM="#d3d7de", AMBER="#ffd23a"),
    "Night": dict(),    # a red filter over everything, maps and pictures too
}
ABOUT = {"Amber": "The usual colours", "Blue": "Cooler, with blue instead of amber", "Green": "Calm, with green instead of amber",
         "Black & White": "No colours, except where they mean something", "Sunlight": "Black and bright, to read outdoors", "Night": "Red and dim, so your eyes stay used to the dark"}
NIGHT = 255, 84, 62     # what is left of red, green and blue

NAME = "Amber"
BG = PANEL = RAISED = LINE = TEXT = DIM = AMBER = CYAN = ""
GREEN, RED = "#7bd88f", "#ff6b5e"


def use(name):
    """Before the other modules read the colours: they copy them."""
    global NAME
    NAME = name if name in THEMES else "Amber"
    globals().update({**THEMES["Amber"], **THEMES[NAME]})


use("Amber")

# ---------------------------------------------------------------- the waterfall
# (place on a scale of 0 to 255, colour), and what the noise in the spectrum's line looks like
MAPS = {
    "Blue to orange": ([(0, (12, 14, 20)), (38, (22, 34, 74)), (82, (24, 92, 150)), (122, (32, 168, 160)), (160, (126, 211, 96)), (196, (255, 202, 58)),
                        (228, (255, 112, 60)), (255, (255, 240, 226))], (58, 110, 150)),
    "Green": ([(0, (8, 12, 9)), (60, (12, 58, 30)), (130, (30, 140, 66)), (200, (120, 226, 110)), (255, (244, 255, 230))], (52, 120, 76)),
    "Grey": ([(0, (12, 13, 15)), (90, (70, 74, 82)), (180, (170, 174, 182)), (255, (255, 255, 255))], (104, 110, 122)),
    "Rainbow": ([(0, (10, 8, 24)), (45, (70, 30, 160)), (90, (30, 90, 240)), (130, (0, 190, 200)), (165, (40, 210, 70)), (200, (250, 230, 40)),
                 (230, (250, 120, 30)), (255, (255, 40, 60))], (96, 80, 180)),
}
CMAP, NOISE = np.zeros(256, np.uint32), [0, 0, 0]       # changed in place, because the other modules hold on to them


def paint(name):
    stops, noise = MAPS.get(name) or MAPS["Blue to orange"]
    xs = [s[0] for s in stops]
    r, g, b = (np.interp(np.arange(256), xs, [s[1][k] for s in stops]).astype(np.uint32) for k in range(3))
    CMAP[:] = 0xFF << 24 | r << 16 | g << 8 | b
    NOISE[:] = noise


paint("")
