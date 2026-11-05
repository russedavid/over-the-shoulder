"""Remember native window coordinates, including displays left of the main screen."""

from pydantic import Field, FiniteFloat, field_validator

from otsc.models import Record


class WindowPlacement(Record):
    frame: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    screen_id: str = ""
    screen_frame: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat] | None = None

    @field_validator("frame")
    @classmethod
    def positive_dimensions(cls, value):
        if min(value[2:]) <= 0:
            raise ValueError("Window dimensions must be positive")
        return value


class ViewCheckpoint(Record):
    window: WindowPlacement | None = None
    say_window: WindowPlacement | None = None
    say_window_visible: bool = True
    say_scroll: tuple[FiniteFloat, FiniteFloat] = (0, 0)
    say_draft_text: str = Field(default="", max_length=300_000)
    scroll: dict[str, tuple[FiniteFloat, FiniteFloat]] = Field(default_factory=dict, max_length=4)
    comments: bool = True
    diff_segment: int = Field(default=0, ge=0, le=2)
    composer_open: bool = False
    click_through: bool = False
    goal_draft: str = Field(default="", max_length=200_000)
    context_draft: str = Field(default="", max_length=300_000)
    speaker_index: int = Field(default=0, ge=0, le=3)
    draft_category: str = ""
    draft_title: str = Field(default="", max_length=2000)
    draft_text: str = Field(default="", max_length=300_000)


def fitted_frame(placement, screens):
    """Preserve the frame; move it only when the display layout requires it."""
    import math

    x, y, width, height = placement.frame
    if not all(math.isfinite(value) for value in placement.frame) or width <= 0 or height <= 0:
        raise ValueError("Invalid saved window frame")
    if not screens:
        return placement.frame
    target = next((screen for screen in screens if screen["id"] == placement.screen_id), None)
    if target and placement.screen_frame == tuple(target["frame"]):
        return placement.frame
    if target and placement.screen_frame:
        x += target["frame"][0] - placement.screen_frame[0]
        y += target["frame"][1] - placement.screen_frame[1]
    if target is None:
        def overlap(screen):
            left, bottom, w, h = screen["visible"]
            return max(0, min(x + width, left + w) - max(x, left)) * max(0, min(y + height, bottom + h) - max(y, bottom))
        target = max(screens, key=overlap)
    left, bottom, available_width, available_height = target["visible"]
    width, height = min(width, available_width), min(height, available_height)
    x = min(max(x, left), left + available_width - width)
    y = min(max(y, bottom), bottom + available_height - height)
    return x, y, width, height


def rect_values(rect):
    return tuple(float(value) for value in (*rect.origin, *rect.size))


def capture_placement(window):
    screen = window.screen()
    return WindowPlacement(
        frame=rect_values(window.frame()),
        screen_id=str(screen.deviceDescription().get("NSScreenNumber", "")) if screen else "",
        screen_frame=rect_values(screen.frame()) if screen else None,
    )


def restore_placement(window, placement):
    import AppKit as A
    from Foundation import NSMakeRect

    screens = [{"id": str(screen.deviceDescription().get("NSScreenNumber", "")),
                "frame": rect_values(screen.frame()), "visible": rect_values(screen.visibleFrame())}
               for screen in A.NSScreen.screens()]
    window.setFrame_display_(NSMakeRect(*fitted_frame(placement, screens)), False)
