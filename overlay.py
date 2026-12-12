"""AppKit status capsule; create and update it on the main thread."""

import math

import objc
from AppKit import (
    NSBackingStoreBuffered,
    NSColor,
    NSEvent,
    NSFont,
    NSFontAttributeName,
    NSLineBreakByWordWrapping,
    NSPanel,
    NSScreen,
    NSStatusWindowLevel,
    NSTextAlignmentLeft,
    NSTextField,
    NSView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorStationary,
    NSWindowCollectionBehaviorTransient,
    NSWindowStyleMaskBorderless,
)
from Foundation import NSAttributedString, NSMakeRect, NSObject
from PyObjCTools import AppHelper

from settings import load_settings

NOTICE_SECONDS = 1.4  # how long the "預覽 開/關" capsule stays up


class StatusOverlay(NSObject):
    """Always-on-top dictation indicator with live transcript preview.

    Idle sessions show just a steady red dot (recording) or orange dot
    (finalizing); as partial transcripts stream in, the capsule widens to
    preview what is being transcribed, then wraps onto more lines. When the
    text outgrows MAX_LINES, the oldest words are dropped so the newest stay
    visible.
    """

    WIDTH = 30
    HEIGHT = 30
    TOP_MARGIN = 18
    DOT_SIZE = 10
    TEXT_SPACING = 8  # gap between dot and preview text
    TEXT_PADDING_RIGHT = 12
    MAX_TEXT_WIDTH = 460  # px; longer text wraps onto the next line
    MAX_LINES = 4  # beyond this, older words scroll away (dropped at the head)
    FONT_SIZE = 13

    def init(self):
        self = objc.super(StatusOverlay, self).init()
        if self is None:
            return None

        self.live_preview_enabled = bool(load_settings().get("live_preview", True))
        self.panel = None
        self.dot_view = None
        self.preview_label = None
        self.preview_font = NSFont.systemFontOfSize_(self.FONT_SIZE)
        self.line_height = math.ceil(
            self.preview_font.ascender()
            - self.preview_font.descender()
            + self.preview_font.leading()
        )
        self.text_width = 0
        self.text_height = 0
        self.screen_frame = None
        self.mode = "hidden"  # hidden / recording / finalizing
        self.preview_text = ""  # latest partial, kept even while preview is off
        self.notice_token = 0
        self.notice_active = False
        self._create_panel()
        return self

    def _current_width(self) -> float:
        if self.text_width <= 0:
            return self.WIDTH
        return self.WIDTH + self.text_width + self.TEXT_PADDING_RIGHT

    def _current_height(self) -> float:
        # One line keeps the original 30px pill; extra lines grow downward.
        extra = max(0, self.text_height - self.line_height)
        return self.HEIGHT + extra

    def _pick_screen_frame(self):
        """Visible frame of the screen under the mouse (or main screen)."""
        point = NSEvent.mouseLocation()
        screen = None
        for candidate in NSScreen.screens():
            frame = candidate.frame()
            min_x = frame.origin.x
            min_y = frame.origin.y
            max_x = frame.origin.x + frame.size.width
            max_y = frame.origin.y + frame.size.height
            if min_x <= point.x <= max_x and min_y <= point.y <= max_y:
                screen = candidate
                break

        if screen is None:
            screen = NSScreen.mainScreen()

        return screen.visibleFrame() if screen is not None else None

    def _screen_rect(self):
        """Panel rect centered top-of-screen for the current capsule size."""
        width = self._current_width()
        height = self._current_height()
        frame = self.screen_frame
        if frame is None:
            return NSMakeRect(40, 40, width, height)
        x = frame.origin.x + (frame.size.width - width) / 2
        y = frame.origin.y + frame.size.height - height - self.TOP_MARGIN
        return NSMakeRect(x, y, width, height)

    def _create_panel(self):
        self.screen_frame = self._pick_screen_frame()
        frame = self._screen_rect()
        self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        self.panel.setFloatingPanel_(True)
        self.panel.setLevel_(NSStatusWindowLevel)
        self.panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorTransient
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorIgnoresCycle
        )
        self.panel.setOpaque_(False)
        self.panel.setHasShadow_(True)
        self.panel.setBackgroundColor_(NSColor.clearColor())
        self.panel.setIgnoresMouseEvents_(True)
        self.panel.setHidesOnDeactivate_(False)

        content = self.panel.contentView()
        content.setWantsLayer_(True)
        layer = content.layer()
        layer.setCornerRadius_(self.WIDTH / 2)
        layer.setMasksToBounds_(True)
        layer.setBackgroundColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.02, 0.02, 0.03, 0.96
            ).CGColor()
        )

        dot_x = (self.WIDTH - self.DOT_SIZE) / 2
        dot_y = (self.HEIGHT - self.DOT_SIZE) / 2
        self.dot_view = NSView.alloc().initWithFrame_(
            NSMakeRect(dot_x, dot_y, self.DOT_SIZE, self.DOT_SIZE)
        )
        self.dot_view.setWantsLayer_(True)
        dot_layer = self.dot_view.layer()
        dot_layer.setCornerRadius_(self.DOT_SIZE / 2)
        dot_layer.setBackgroundColor_(NSColor.systemRedColor().CGColor())
        content.addSubview_(self.dot_view)

        self.preview_label = NSTextField.wrappingLabelWithString_("")
        self.preview_label.setFont_(self.preview_font)
        self.preview_label.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.92, 0.92, 0.94, 0.92
            )
        )
        self.preview_label.setAlignment_(NSTextAlignmentLeft)
        self.preview_label.setLineBreakMode_(NSLineBreakByWordWrapping)
        self.preview_label.setMaximumNumberOfLines_(0)
        self.preview_label.setHidden_(True)
        content.addSubview_(self.preview_label)

        self.hide()

    def _set_dot_color(self, color):
        if not self.dot_view:
            return
        dot_layer = self.dot_view.layer()
        if dot_layer:
            dot_layer.setBackgroundColor_(color.CGColor())

    def _single_line_width(self, text: str) -> int:
        attributed = NSAttributedString.alloc().initWithString_attributes_(
            text, {NSFontAttributeName: self.preview_font}
        )
        return math.ceil(attributed.size().width) + 6

    def _wrapped_height(self, text: str, width: float) -> int:
        """Height the label needs to show text wrapped at width."""
        self.preview_label.setStringValue_(text)
        size = self.preview_label.cell().cellSizeForBounds_(
            NSMakeRect(0, 0, width, 100000)
        )
        return math.ceil(size.height)

    def _layout_text(self, text: str) -> str:
        """Size the label for text; drop the oldest words past MAX_LINES."""
        width = self._single_line_width(text)
        if width <= self.MAX_TEXT_WIDTH:
            self.text_width = width
            self.text_height = self.line_height
            return text

        self.text_width = self.MAX_TEXT_WIDTH
        max_height = self.line_height * self.MAX_LINES
        if self._wrapped_height(text, self.text_width) <= max_height:
            self.text_height = self._wrapped_height(text, self.text_width)
            return text

        # Binary-search the smallest cut that fits, keeping the newest words.
        low, high = 1, len(text) - 1
        while low < high:
            mid = (low + high) // 2
            if self._wrapped_height("…" + text[mid:], self.text_width) <= max_height:
                high = mid
            else:
                low = mid + 1
        text = "…" + text[low:]
        self.text_height = self._wrapped_height(text, self.text_width)
        return text

    def _apply_width(self):
        """Resize the capsule around the preview text (instant, no animation)."""
        if not self.panel:
            return
        height = self._current_height()
        # Content view is bottom-up: keep the dot on the first line, and the
        # text block padded the same as a single-line pill.
        dot_y = height - (self.HEIGHT + self.DOT_SIZE) / 2
        dot_frame = self.dot_view.frame()
        dot_frame.origin.y = dot_y
        self.dot_view.setFrame_(dot_frame)

        padding = (self.HEIGHT - self.line_height) / 2
        self.preview_label.setFrame_(
            NSMakeRect(
                self.WIDTH - (self.WIDTH - self.DOT_SIZE) / 2 + self.TEXT_SPACING,
                padding,
                self.text_width,
                max(self.text_height, 0),
            )
        )
        self.preview_label.setHidden_(self.text_width <= 0)
        self.panel.setFrame_display_(self._screen_rect(), True)

    def _set_text(self, text: str):
        """Show text in the capsule, or collapse to just the dot when empty."""
        if text:
            self.preview_label.setStringValue_(self._layout_text(text))
        else:
            self.preview_label.setStringValue_("")
            self.text_width = 0
            self.text_height = 0
        self._apply_width()

    def _render_session(self):
        """Redraw the recording/finalizing view from the current state."""
        color = (
            NSColor.systemOrangeColor()
            if self.mode == "finalizing"
            else NSColor.systemRedColor()
        )
        self._set_dot_color(color)
        self._set_text(self.preview_text if self.live_preview_enabled else "")
        self.panel.orderFrontRegardless()

    def _cancel_notice(self):
        self.notice_token += 1
        self.notice_active = False

    def show_recording(self):
        if not self.panel:
            return
        self._cancel_notice()
        # Pick the screen once per session so the capsule doesn't jump
        # between displays while the mouse moves.
        self.screen_frame = self._pick_screen_frame()
        self.mode = "recording"
        self.preview_text = ""
        self._render_session()

    def show_finalizing(self):
        if not self.panel:
            return
        self.mode = "finalizing"
        if not self.notice_active:
            self._render_session()

    def show_partial(self, text: str):
        if not self.panel:
            return
        text = text.replace("\n", " ").strip()
        if not text:
            return
        self.preview_text = text
        if self.live_preview_enabled and not self.notice_active:
            self._set_text(text)

    def show_notice(self, text: str):
        """Briefly show a message (e.g. preview toggled), then go back."""
        if not self.panel:
            return
        self.notice_token += 1
        token = self.notice_token
        self.notice_active = True
        if self.mode == "hidden":
            self.screen_frame = self._pick_screen_frame()
        self._set_dot_color(NSColor.systemBlueColor())
        self._set_text(text)
        self.panel.orderFrontRegardless()
        AppHelper.callLater(NOTICE_SECONDS, self._end_notice, token)

    def _end_notice(self, token: int):
        if token != self.notice_token:
            return  # a newer notice or a new recording took over
        self.notice_active = False
        if self.mode == "hidden":
            self.hide()
        else:
            self._render_session()

    def hide(self):
        self.mode = "hidden"
        self.preview_text = ""
        if self.notice_active:
            return  # let the notice finish; _end_notice hides afterwards
        if self.panel:
            self.panel.orderOut_(None)
        if self.preview_label:
            self.preview_label.setStringValue_("")
        self.text_width = 0
        self.text_height = 0
