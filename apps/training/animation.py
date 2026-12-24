"""
The 3D drill animation: what a drill's movement data looks like, and the only
check it goes through.

An animation is DATA, never code. The frontend has one 3D player
(features/training/components/DrillPlayer); a row holds only where the feet,
the hips and the ball are over one loop, so a new drill needs no deploy and a
bad one can run nothing. ``validate_animation`` runs from
``ExerciseMedia.clean()``, so the admin, the library import, a script and the
seed command are all held to it.

Metres and seconds. The player faces +z, his right side is -x, the turf is
y = 0. Every time is inside one loop: 0 <= t < loop, ascending.

  v           1
  loop        seconds in one loop
  view        the camera it opens on: front / side / back / top
  right_foot  [t, x, y, z, turn, lift]   the ANKLE; turn + is toes to his left,
              lift + is toes up (radians). Or, with the sole on the ball,
              [t, "sole", along, turn, lift, side]: the player works out the
              ankle; along = heel to toe, side = across the foot.
  left_foot   the same; left out = the right foot mirrored, half a loop later
  body        [t, x, y, z, turn, side_lean, forward_lean]   the hips
  ball        [t, x, z] on the turf, or with in_air [t, x, z, y]; left out for
              a drill without a ball
  in_air      true = the ball flies between its keys (gravity)
  touches     [[t, "R" | "L"]]   where a foot meets the ball
  path_from   the time the ball's drawn path starts; left out = no path
  travel      metres forward per loop: the ground moves under him, and the
              feet are written in ground space
  cones       "square" / "line"
"""

import json
import math

from django.core.exceptions import ValidationError

VERSION = 1
MAX_BYTES = 32 * 1024
MAX_KEYS = 120
VIEWS = ("front", "side", "back", "top")
CONES = ("square", "line")
FIELDS = frozenset({
    "v", "loop", "view", "right_foot", "left_foot", "body", "ball", "in_air",
    "touches", "path_from", "travel", "cones",
})
REACH = 5  # metres: nothing in one loop is further out than this (plus travel)


def _number(value) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _fail(message):
    raise ValidationError(f"Animation: {message}")


def _keys(data, name, width, *, loop, reach, sole=False):
    """One list of timed keys: the right width, finite, inside the loop, ascending."""
    rows = data.get(name)
    if not isinstance(rows, list) or not 2 <= len(rows) <= MAX_KEYS:
        _fail(f"{name} needs 2 to {MAX_KEYS} keys.")
    last = -1.0
    for index, row in enumerate(rows):
        where = f"{name}[{index}]"
        if not isinstance(row, list):
            _fail(f"{where} must be a list.")
        on_ball = sole and len(row) > 1 and row[1] == "sole"
        numbers = [row[0], *row[2:]] if on_ball else row
        if len(row) != (6 if on_ball else width) or not all(_number(v) for v in numbers):
            _fail(f"{where} must be {6 if on_ball else width} values, all numbers"
                  + (' (or start [t, "sole", …]).' if sole else "."))
        if any(abs(value) > reach for value in numbers[1:]):
            _fail(f"{where} is further than {reach:g} m away.")
        if not 0 <= row[0] < loop or row[0] <= last:
            _fail(f"{where}: times must rise and stay inside the loop.")
        last = row[0]
    return rows


def validate_animation(data):
    """A ValidationError sentence, or nothing."""
    if not isinstance(data, dict):
        _fail("must be an object.")
    if len(json.dumps(data, separators=(",", ":"))) > MAX_BYTES:
        _fail(f"is over {MAX_BYTES // 1024} KB.")
    unknown = sorted(set(data) - FIELDS)
    if unknown:
        _fail(f"unknown field {', '.join(unknown)}.")
    if data.get("v") != VERSION or isinstance(data.get("v"), bool):
        _fail(f"v must be {VERSION}.")

    loop = data.get("loop")
    if not _number(loop) or not 0.2 <= loop <= 30:
        _fail("loop must be 0.2 to 30 seconds.")
    if data.get("view", "front") not in VIEWS:
        _fail(f"view must be one of {', '.join(VIEWS)}.")
    if data.get("cones") is not None and data["cones"] not in CONES:
        _fail(f"cones must be one of {', '.join(CONES)}.")
    travel = data.get("travel", 0)
    if not _number(travel) or not 0 <= travel <= 20:
        _fail("travel must be 0 to 20 metres.")
    if not isinstance(data.get("in_air", False), bool):
        _fail("in_air must be true or false.")

    ball = data.get("ball")
    in_air = data.get("in_air", False)
    if ball is None and (in_air or data.get("touches") or data.get("path_from") is not None):
        _fail("touches, path_from and in_air need a ball.")
    if ball is not None:
        _keys(data, "ball", 4 if in_air else 3, loop=loop, reach=REACH)

    sole = ball is not None and not in_air
    _keys(data, "right_foot", 6, loop=loop, reach=REACH + travel, sole=sole)
    if data.get("left_foot") is not None:
        _keys(data, "left_foot", 6, loop=loop, reach=REACH + travel, sole=sole)
    _keys(data, "body", 7, loop=loop, reach=REACH)

    touches = data.get("touches")
    if touches is not None:
        if not isinstance(touches, list) or len(touches) > MAX_KEYS or not all(
            isinstance(row, list) and len(row) == 2 and _number(row[0])
            and 0 <= row[0] < loop and row[1] in ("R", "L")
            for row in touches
        ):
            _fail('touches must be [time, "R" or "L"], inside the loop.')
    path_from = data.get("path_from")
    if path_from is not None and (not _number(path_from) or not 0 <= path_from < loop):
        _fail("path_from must be inside the loop.")
