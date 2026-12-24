"""
The 3D drill animation: what a drill's movement data looks like, and the only
check it goes through.

An animation is DATA, never code. The frontend has one 3D player
(features/training/components/DrillPlayer); a row holds only what moves and what
stands around over one loop, so a new drill needs no deploy and a bad one can
run nothing. ``validate_animation`` runs from ``ExerciseMedia.clean()``, so the
admin, the library import, a script and the seed command are all held to it.

Metres and seconds. The player faces +z, his right side is -x, the turf is
y = 0. Every time is inside one loop: 0 <= t < loop, ascending.

BOTH VERSIONS

  v           1 = feet, hips, a ball and cones; 2 = that and the kit below
  loop        seconds in one loop
  view        the camera it opens on: front / side / back / top
  right_foot  [t, x, y, z, turn, lift]   the ANKLE; turn + is toes to his left,
              lift + is toes up (radians). Or, with the sole on the ball,
              [t, "sole", along, turn, lift, side]: the player works out the
              ankle; along = heel to toe, side = across the foot.
  left_foot   the same; left out = the right foot mirrored, half a loop later
  body        [t, x, y, z, turn, side_lean, forward_lean]   the hips
  ball        [t, x, z] on the turf; left out for a drill without a ball
  touches     [[t, "R" | "L"]]   where a foot meets the ball
  path_from   the time the ball's drawn path starts; left out = no path
  travel      metres forward per loop: the ground moves under him, and the
              feet are written in ground space

VERSION 1 ONLY

  in_air      true = the ball is [t, x, z, y] and flies between all its keys
  cones       "square" / "line"

VERSION 2 (an app without it skips the row)

  left_foot   also "same" (mirrored at the same moment) or "alternate"
  feet        a 7th value: roll
  body        up to three more: twist (chest against hips), hip_pitch, hip_roll.
              Without them the hips take a share of the lean; lying down needs them
  right_hand  [t, x, y, z] the WRIST in the hall, [t, "body", x, y, z] from the
              middle of the chest, or [t, "free"]; left out = the arm swings
  left_hand   the same, or "same" / "alternate"
  elbows      auto / out / back / down / up: where they bend to
  look        "ball" / "ahead" / [x, y, z]
  ball        each key says how: [t, x, z] rolls, [t, x, z, y] flies (gravity),
              [t, "hands"] is held, [t, "hands", 1] is held by the first of
              ``others``, [t, "gone"] is out of the picture
  touches     also right_thigh, left_thigh, head, chest, right_hand, left_hand,
              and "bounce": a wall, a post, anything that is not him
  travel      also negative, or [x, z]
  props       things: {"type", "at": [x, z] or [x, y, z], "turn", ...}, see PROPS
  others      up to three more players: {"at": [x, z], "turn", and any of
              right_foot, left_foot, body, right_hand, left_hand, elbows, look},
              written in his own space
  camera      {"at": [x, y, z], "fit": [wide, high], "side": {"at", "fit"},
              "follow": true}
"""

import json
import math

from django.core.exceptions import ValidationError

VERSIONS = (1, 2)
MAX_BYTES = 32 * 1024
MAX_KEYS = 120
VIEWS = ("front", "side", "back", "top")
CONES = ("square", "line")
BOTH = frozenset({
    "v", "loop", "view", "right_foot", "left_foot", "body", "ball", "touches",
    "path_from", "travel",
})
FIGURE = frozenset({
    "right_foot", "left_foot", "body", "right_hand", "left_hand", "elbows", "look",
})
FIELDS = {
    1: BOTH | {"in_air", "cones"},
    2: BOTH | FIGURE | {"props", "others", "camera"},
}
# Metres: nothing in one loop is further out than this (plus travel).
REACH = {1: 5, 2: 15}
MIRRORED = ("same", "alternate")
ELBOWS = ("auto", "out", "back", "down", "up")
TOUCHES = {
    1: ("R", "L"),
    2: ("R", "L", "right_thigh", "left_thigh", "head", "chest", "right_hand",
        "left_hand", "bounce"),
}
HOLDS = (
    "right_hand", "left_hand", "hands", "shoulders", "chest", "hips",
    "right_foot", "left_foot",
)
COLOURS = (
    "white", "black", "grey", "green", "orange", "yellow", "red", "blue", "wood",
)
MAX_PROPS, MAX_THINGS, MAX_OTHERS = 40, 200, 3

# Every prop, and the sizes it listens to. The player draws exactly these.
PROPS = {
    "cone": "radius height", "tall_cone": "radius height", "pole": "height radius",
    "flag": "height width", "hurdle": "height width", "ladder": "count gap width",
    "ring": "radius", "goal": "width height depth", "wall": "width height",
    "dummy": "height", "ball": "",
    "box": "width height depth", "bench": "length height width", "mat": "length width",
    "dumbbell": "length radius", "barbell": "length radius", "kettlebell": "radius",
    "medicine_ball": "radius", "pullup_bar": "width height",
    "band": "from to radius", "skipping_rope": "turns",
    "block": "width height depth", "cylinder": "radius height", "sphere": "radius",
    "rod": "length radius from to",
    "line": "points width dashed arrow", "circle": "radius width",
    "zone": "width depth radius",
}
PLACING = frozenset({"type", "at", "turn", "tilt", "roll", "colour", "repeat", "hold", "keys"})


def _number(value) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _numbers(value, *lengths) -> bool:
    return isinstance(value, list) and len(value) in lengths and all(_number(v) for v in value)


def _fail(message):
    raise ValidationError(f"Animation: {message}")


def _choice(value, name, options):
    if value not in options:
        _fail(f"{name} must be one of {', '.join(options)}.")


def _fields(data, name, allowed):
    if not isinstance(data, dict):
        _fail(f"{name} must be an object.")
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        _fail(f"{name} has an unknown field: {', '.join(unknown)}.")


# ---------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------

def _keys(rows, name, widths, *, loop, reach, words=None):
    """
    One list of timed keys: finite, inside the loop, ascending. A row is ``widths``
    numbers long, or it names one of ``words`` after its time: the word → how many
    numbers follow it.
    """
    words = words or {}
    if not isinstance(rows, list) or not 2 <= len(rows) <= MAX_KEYS:
        _fail(f"{name} needs 2 to {MAX_KEYS} keys.")
    size = " or ".join(str(w) for w in widths)
    last = -1.0
    for index, row in enumerate(rows):
        where = f"{name}[{index}]"
        if not isinstance(row, list) or not row:
            _fail(f"{where} must be a list.")
        word = row[1] if len(row) > 1 and isinstance(row[1], str) else None
        numbers = row if word is None else [row[0], *row[2:]]
        right_size = len(row) in widths if word is None else len(row) - 2 in words.get(word, ())
        if not right_size or not all(_number(v) for v in numbers):
            hint = "".join(f' or start [t, "{w}", …]' for w in words)
            _fail(f"{where} must be {size} values, all numbers{hint}.")
        if any(abs(value) > reach for value in numbers[1:]):
            _fail(f"{where} is further than {reach:g} m away.")
        if not 0 <= row[0] < loop or row[0] <= last:
            _fail(f"{where}: times must rise and stay inside the loop.")
        last = row[0]
    return rows


def _same_width(rows, name):
    if len({len(row) for row in rows}) > 1:
        _fail(f"every {name} key must have as many values as the first.")


def _figure(data, name, *, version, loop, travel, sole):
    """One player's feet, hips, hands. ``name`` is '' for the player himself."""
    reach = REACH[version]
    foot = {"loop": loop, "reach": reach + travel, "words": {"sole": (4,)} if sole else None}
    widths = (6,) if version == 1 else (6, 7)
    if not name or data.get("right_foot") is not None:
        _keys(data.get("right_foot"), f"{name}right_foot", widths, **foot)
    left = data.get("left_foot")
    if version == 2 and isinstance(left, str):
        _choice(left, f"{name}left_foot", MIRRORED)
    elif left is not None:
        _keys(left, f"{name}left_foot", widths, **foot)
    if not name or data.get("body") is not None:
        _keys(data.get("body"), f"{name}body", (7,) if version == 1 else (7, 8, 9, 10), loop=loop, reach=reach)
        _same_width(data["body"], f"{name}body")
    if version == 1:
        return

    hand = {"loop": loop, "reach": reach, "words": {"body": (3,), "free": (0,)}}
    if data.get("right_hand") is not None:
        _keys(data["right_hand"], f"{name}right_hand", (4,), **hand)
    left = data.get("left_hand")
    if isinstance(left, str):
        _choice(left, f"{name}left_hand", MIRRORED)
        if data.get("right_hand") is None:
            _fail(f'{name}left_hand "{left}" needs a right_hand.')
    elif left is not None:
        _keys(left, f"{name}left_hand", (4,), **hand)
    if data.get("elbows") is not None:
        _choice(data["elbows"], f"{name}elbows", ELBOWS)
    look = data.get("look")
    if look is not None and look not in ("ball", "ahead") and not _numbers(look, 3):
        _fail(f'{name}look must be "ball", "ahead" or [x, y, z].')


# ---------------------------------------------------------------------------
# props, others, camera
# ---------------------------------------------------------------------------

def _prop(prop, name, *, loop):
    """One thing; how many of it there are."""
    if not isinstance(prop, dict):
        _fail(f"{name} must be an object.")
    kind = prop.get("type")
    if not isinstance(kind, str) or kind not in PROPS:
        _fail(f"{name}.type must be one of {', '.join(PROPS)}.")
    sizes = PROPS[kind].split()
    _fields(prop, f"{name} ({kind})", PLACING | set(sizes))

    if "at" in prop and not (_numbers(prop["at"], 2, 3) and all(abs(v) <= 30 for v in prop["at"])):
        _fail(f"{name}.at must be [x, z] or [x, y, z], within 30 m.")
    for field in ("turn", "tilt", "roll"):
        if field in prop and not _number(prop[field]):
            _fail(f"{name}.{field} must be a number (radians).")
    if "colour" in prop:
        _choice(prop["colour"], f"{name}.colour", COLOURS)
    for field in ("width", "height", "depth", "length", "radius", "gap"):
        if field in prop and not (_number(prop[field]) and 0.005 <= prop[field] <= 15):
            _fail(f"{name}.{field} must be 0.005 to 15 metres.")
    if "count" in prop and not (isinstance(prop["count"], int) and _number(prop["count"]) and 1 <= prop["count"] <= 40):
        _fail(f"{name}.count must be 1 to 40.")
    if "turns" in prop and not (_number(prop["turns"]) and 0.5 <= prop["turns"] <= 60):
        _fail(f"{name}.turns must be 0.5 to 60 in one loop.")
    for field in ("dashed", "arrow"):
        if field in prop and not isinstance(prop[field], bool):
            _fail(f"{name}.{field} must be true or false.")
    if "points" in prop:
        points = prop["points"]
        if not isinstance(points, list) or not 2 <= len(points) <= 40 or not all(_numbers(p, 2, 3) for p in points):
            _fail(f"{name}.points must be 2 to 40 of [x, z] or [x, y, z].")
    for field in ("from", "to"):
        if field in prop and prop[field] not in HOLDS and not _numbers(prop[field], 3):
            _fail(f"{name}.{field} must be [x, y, z] or one of {', '.join(HOLDS)}.")
    if "hold" in prop:
        _choice(prop["hold"], f"{name}.hold", HOLDS)
    if "keys" in prop:
        _keys(prop["keys"], f"{name}.keys", (4, 5, 6, 7), loop=loop, reach=REACH[2])

    if "repeat" not in prop:
        return 1
    repeat = prop["repeat"]
    _fields(repeat, f"{name}.repeat", ("count", "step"))
    count = repeat.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 40 or not _numbers(repeat.get("step"), 2, 3):
        _fail(f'{name}.repeat must be {{"count": 1 to 40, "step": [x, z]}}.')
    return count


def _shot(shot, name, extra=()):
    _fields(shot, name, ("at", "fit", *extra))
    if "at" in shot and not (_numbers(shot["at"], 3) and all(abs(v) <= 12 for v in shot["at"])):
        _fail(f"{name}.at must be [x, y, z], within 12 m.")
    if "fit" in shot and not (_numbers(shot["fit"], 2) and all(0.5 <= v <= 15 for v in shot["fit"])):
        _fail(f"{name}.fit must be [wide, high], 0.5 to 15 metres.")


def _kit(data, *, loop, travel):
    props = data.get("props")
    if props is not None:
        if not isinstance(props, list) or len(props) > MAX_PROPS:
            _fail(f"props must be a list of at most {MAX_PROPS}.")
        if sum(_prop(prop, f"props[{i}]", loop=loop) for i, prop in enumerate(props)) > MAX_THINGS:
            _fail(f"props repeat to more than {MAX_THINGS} things.")

    others = data.get("others")
    if others is not None:
        if not isinstance(others, list) or len(others) > MAX_OTHERS:
            _fail(f"others must be a list of at most {MAX_OTHERS}.")
        for i, other in enumerate(others):
            _fields(other, f"others[{i}]", FIGURE | {"at", "turn"})
            if not (_numbers(other.get("at"), 2) and all(abs(v) <= REACH[2] for v in other["at"])):
                _fail(f"others[{i}].at must be [x, z], within {REACH[2]} m.")
            if "turn" in other and not _number(other["turn"]):
                _fail(f"others[{i}].turn must be a number (radians).")
            _figure(other, f"others[{i}].", version=2, loop=loop, travel=travel, sole=False)

    camera = data.get("camera")
    if camera is not None:
        _shot(camera, "camera", ("side", "follow"))
        if "side" in camera:
            _shot(camera["side"], "camera.side")
        if not isinstance(camera.get("follow", False), bool):
            _fail("camera.follow must be true or false.")


# ---------------------------------------------------------------------------
# the whole thing
# ---------------------------------------------------------------------------

def _travel(value, version) -> float:
    """How far the ground moves in one loop."""
    if version == 1:
        if not _number(value) or not 0 <= value <= 20:
            _fail("travel must be 0 to 20 metres.")
        return value
    parts = value if isinstance(value, list) else [0, value]
    if not _numbers(parts, 2) or any(abs(v) > 20 for v in parts):
        _fail("travel must be metres per loop, or [x, z], up to 20.")
    return max(abs(v) for v in parts)


def _ball(data, *, version, loop):
    ball, reach = data["ball"], REACH[version]
    if version == 1:
        _keys(ball, "ball", (4,) if data.get("in_air", False) else (3,), loop=loop, reach=reach)
        return
    _keys(ball, "ball", (3, 4), loop=loop, reach=reach, words={"hands": (0, 1), "gone": (0,)})
    others = data.get("others")
    count = len(others) if isinstance(others, list) else 0
    for index, row in enumerate(ball):
        if row[1] == "hands" and len(row) == 3 and row[2] not in range(1, count + 1):
            _fail(f"ball[{index}]: there is no such player in others.")
    if ball[0][1] == "gone":
        _fail('ball can\'t start "gone": the first key says where it is.')


def validate_animation(data):
    """A ValidationError sentence, or nothing."""
    if not isinstance(data, dict):
        _fail("must be an object.")
    if len(json.dumps(data, separators=(",", ":"))) > MAX_BYTES:
        _fail(f"is over {MAX_BYTES // 1024} KB.")
    version = data.get("v")
    if version not in VERSIONS or isinstance(version, bool):
        _fail(f"v must be {' or '.join(str(v) for v in VERSIONS)}.")
    unknown = sorted(set(data) - FIELDS[version])
    if unknown:
        later = version == 1 and set(unknown) <= FIELDS[2]
        _fail(f"unknown field {', '.join(unknown)}" + (" (that takes v 2)." if later else "."))

    loop = data.get("loop")
    if not _number(loop) or not 0.2 <= loop <= 30:
        _fail("loop must be 0.2 to 30 seconds.")
    _choice(data.get("view", "front"), "view", VIEWS)
    if data.get("cones") is not None:
        _choice(data["cones"], "cones", CONES)
    travel = _travel(data.get("travel", 0), version)
    if not isinstance(data.get("in_air", False), bool):
        _fail("in_air must be true or false.")

    ball = data.get("ball")
    in_air = data.get("in_air", False)
    if ball is None and (in_air or data.get("touches") or data.get("path_from") is not None):
        _fail("touches, path_from and in_air need a ball.")
    if ball is not None:
        _ball(data, version=version, loop=loop)
    _figure(data, "", version=version, loop=loop, travel=travel, sole=ball is not None and not in_air)
    if version == 2:
        _kit(data, loop=loop, travel=travel)

    touches = data.get("touches")
    names = TOUCHES[version]
    if touches is not None:
        if not isinstance(touches, list) or len(touches) > MAX_KEYS or not all(
            isinstance(row, list) and len(row) == 2 and _number(row[0])
            and 0 <= row[0] < loop and row[1] in names
            for row in touches
        ):
            _fail(f"touches must be [time, one of {', '.join(names)}], inside the loop.")
    path_from = data.get("path_from")
    if path_from is not None and (not _number(path_from) or not 0 <= path_from < loop):
        _fail("path_from must be inside the loop.")
