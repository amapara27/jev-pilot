"""Show voice progress in a nonactivating native panel; keep AppKit on the main thread."""

from threading import Lock
from time import monotonic

import AppKit as Cocoa
from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop, NSTimer


WIDTH, PAD, ICON, RADIUS = 400, 16, 18, 14
# state → (title, SF Symbol, tint); tints are semantic system colors so they track appearance.
STATES = {'loading': ('Loading', 'hourglass', 'secondaryLabelColor'),
          'ready': ('Ready', 'mic', 'secondaryLabelColor'),
          'listening': ('Listening', 'waveform', 'systemRedColor'),
          'processing': ('Transcribing', 'text.bubble', 'controlAccentColor'),
          'thinking': ('Thinking', 'ellipsis.circle', 'controlAccentColor'),
          'working': ('Working', 'bolt.fill', 'controlAccentColor'),
          'approval': ('Approval needed', 'hand.raised.fill', 'systemOrangeColor'),
          'completed': ('Completed', 'checkmark.circle.fill', 'systemGreenColor'),
          'unheard': ('Try again', 'ear', 'secondaryLabelColor'),
          'failed': ('Command stopped', 'exclamationmark.circle.fill', 'systemRedColor'),
          'cancelled': ('Cancelled', 'xmark.circle', 'secondaryLabelColor')}


BUTTONS = 32  # height of the button row: Approve/Deny while an approval waits, Stop while a command runs
OUTLINE_SECONDS = 1.0  # how long a step's target stays outlined


class _Button(Cocoa.NSButton):
    """The panel never becomes key, so the first click must reach the button."""

    def acceptsFirstMouse_(self, event):
        return True


class _Answer(Cocoa.NSObject):
    """Objective-C target for the buttons; forwards the choice to Python."""

    def approve_(self, sender):
        self.answer(True)

    def deny_(self, sender):
        self.answer(False)

    def stop_(self, sender):
        self.stop()


def label(size, weight, color):
    field = Cocoa.NSTextField.labelWithString_('')
    field.setFont_(Cocoa.NSFont.systemFontOfSize_weight_(size, weight))
    field.setTextColor_(getattr(Cocoa.NSColor, color)())
    return field


class VoiceStatus:
    """Coalesce worker updates and display readable state without stealing editor focus."""

    def __init__(self, *, enabled=True):
        self.lock = Lock()
        self.state, self.message = 'loading', 'Loading speech model…'
        self.panel = self.timer = None
        self.busy = False
        self.shown = None
        self.answer = None
        self.badges = []
        self.outline = None
        self.on_stop = None  # set while a command runs
        self.approval_started = None
        if not enabled:
            return
        # A bare CLI process may not receive clicks; accessory allows them without a Dock icon or activation.
        self.app = Cocoa.NSApplication.sharedApplication()
        self.app.setActivationPolicy_(Cocoa.NSApplicationActivationPolicyAccessory)
        screen = Cocoa.NSScreen.mainScreen().visibleFrame()
        self.width = min(WIDTH, screen.size.width - 32)
        rect = Cocoa.NSMakeRect(screen.origin.x + (screen.size.width - self.width) / 2,
                                screen.origin.y + 28, self.width, 64)
        self.panel = Cocoa.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, Cocoa.NSWindowStyleMaskNonactivatingPanel | Cocoa.NSWindowStyleMaskBorderless,
            Cocoa.NSBackingStoreBuffered, False)
        self.panel.setReleasedWhenClosed_(False)
        self.panel.setLevel_(Cocoa.NSFloatingWindowLevel)
        self.panel.setHidesOnDeactivate_(False)
        self.panel.setIgnoresMouseEvents_(True)
        self.panel.setCollectionBehavior_(Cocoa.NSWindowCollectionBehaviorCanJoinAllSpaces
                                         | Cocoa.NSWindowCollectionBehaviorFullScreenAuxiliary)
        # A clear window lets the rounded material define the shape and the system shadow follow it.
        self.panel.setOpaque_(False)
        self.panel.setBackgroundColor_(Cocoa.NSColor.clearColor())
        self.panel.setHasShadow_(True)
        content = Cocoa.NSVisualEffectView.alloc().initWithFrame_(Cocoa.NSMakeRect(0, 0, self.width, 64))
        content.setMaterial_(Cocoa.NSVisualEffectMaterialHUDWindow)
        content.setBlendingMode_(Cocoa.NSVisualEffectBlendingModeBehindWindow)
        content.setState_(Cocoa.NSVisualEffectStateActive)
        content.setMaskImage_(self.mask())
        self.panel.setContentView_(content)
        self.icon = Cocoa.NSImageView.alloc().initWithFrame_(Cocoa.NSZeroRect)
        self.heading = label(13, Cocoa.NSFontWeightSemibold, 'labelColor')
        self.brand = label(11, Cocoa.NSFontWeightMedium, 'tertiaryLabelColor')
        self.brand.setStringValue_('Jev Pilot')
        self.brand.setAlignment_(Cocoa.NSTextAlignmentRight)
        self.detail = Cocoa.NSTextField.wrappingLabelWithString_('')
        self.detail.setFont_(Cocoa.NSFont.systemFontOfSize_(13))
        self.detail.setTextColor_(Cocoa.NSColor.secondaryLabelColor())
        self.detail.setMaximumNumberOfLines_(3)
        self.target = _Answer.alloc().init()
        self.target.answer = self._answer
        self.target.stop = lambda: self.on_stop and self.on_stop()
        self.buttons = []
        for title, action, key in (('Deny', 'deny:', '\x1b'), ('Approve', 'approve:', '\r'), ('Stop', 'stop:', '')):
            button = _Button.buttonWithTitle_target_action_(title, self.target, action)
            button.setKeyEquivalent_(key)
            button.setHidden_(True)
            self.buttons.append(button)
        for view in (self.icon, self.heading, self.brand, self.detail, *self.buttons):
            content.addSubview_(view)
        self.render()
        self.panel.orderFrontRegardless()
        self.timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.05, True, lambda _: self.render())
        self.pump()

    @staticmethod
    def mask():
        """Stretchable rounded mask: behind-window blur ignores layer corner radii."""

        side = RADIUS * 2 + 1
        image = Cocoa.NSImage.imageWithSize_flipped_drawingHandler_(
            Cocoa.NSMakeSize(side, side), False,
            lambda rect: Cocoa.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, RADIUS, RADIUS).fill() or True)
        image.setCapInsets_(Cocoa.NSEdgeInsetsMake(RADIUS, RADIUS, RADIUS, RADIUS))
        image.setResizingMode_(Cocoa.NSImageResizingModeStretch)
        return image

    def update(self, state, message=''):
        """Keep an active action or approval visible while more speech is captured."""

        with self.lock:
            if self.busy and state in {'listening', 'processing', 'unheard', 'cancelled'}:
                return
            self.busy = state in {'working', 'approval'}
            if state == 'approval' and self.state != 'approval':
                self.approval_started = monotonic()
                self.answer = None  # a click from an earlier approval never carries over
            self.state, self.message = state, message

    def thinking(self, waiting):
        """Swap Working and Thinking around a Jev request; approvals and refusals stay as they are."""

        shown, wanted = ('working', 'thinking') if waiting else ('thinking', 'working')
        with self.lock:
            if self.state == shown:
                self.state = wanted

    def _answer(self, approved):
        with self.lock:
            if self.state == 'approval' and self.answer is None:
                self.answer = approved

    def spoken_answer(self, text, held_at):
        """Only a fresh push-to-talk hold can answer the current prompt once."""

        word = text.strip().casefold().rstrip('.!?')
        with self.lock:
            if (self.state == 'approval' and self.answer is None and word in {'yes', 'no'}
                    and self.approval_started is not None and held_at > self.approval_started):
                self.answer = word == 'yes'
                return True
        return False

    def approval(self):
        """The panel's Approve/Deny answer, or None while it waits."""

        with self.lock:
            answer, self.answer = self.answer, None
            return answer

    @staticmethod
    def overlay(x, y, width, height):
        """A click-through window that never takes focus, in Cocoa coordinates."""

        panel = Cocoa.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            Cocoa.NSMakeRect(x, y, width, height), Cocoa.NSWindowStyleMaskNonactivatingPanel |
            Cocoa.NSWindowStyleMaskBorderless, Cocoa.NSBackingStoreBuffered, False)
        panel.setReleasedWhenClosed_(False)
        panel.setLevel_(Cocoa.NSFloatingWindowLevel)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setCollectionBehavior_(Cocoa.NSWindowCollectionBehaviorCanJoinAllSpaces |
                                     Cocoa.NSWindowCollectionBehaviorFullScreenAuxiliary)
        return panel

    def show_step(self, text, frame=None):
        """Say what happens next and outline its target; `frame` is x, y, width, height from the top left."""

        with self.lock:
            if self.state in {'working', 'thinking', 'approval'}:
                self.message = text if self.state != 'approval' else self.message
        self.hide_outline()
        if frame is not None and self.panel is not None:
            x, y, width, height = frame
            top = Cocoa.NSScreen.screens()[0].frame().size.height
            self.outline = self.overlay(x - 4, top - y - height - 4, width + 8, height + 8)
            self.outline.setOpaque_(False)
            self.outline.setBackgroundColor_(Cocoa.NSColor.clearColor())
            view = self.outline.contentView()
            view.setWantsLayer_(True)
            view.layer().setBorderWidth_(3)
            view.layer().setCornerRadius_(6)
            view.layer().setBorderColor_(Cocoa.NSColor.controlAccentColor().CGColor())
            self.outline.orderFrontRegardless()
            self.outline_expires = monotonic() + OUTLINE_SECONDS
        self.pump()

    def hide_outline(self):
        if self.outline is not None:
            self.outline.close()
            self.outline = None

    def show_badges(self, positions):
        """Place click-through numbers in global AX coordinates without activating the app."""

        for badge in self.badges:
            badge.close()
        self.badges.clear()
        if not positions or self.panel is None:
            return
        self.badges_expire = monotonic() + 60
        top = Cocoa.NSScreen.screens()[0].frame().size.height
        occupied = set()
        for number, x, y in positions:
            x, y = round(x), round(top - y) - 20
            while (x // 26, y // 20) in occupied:
                x += 26
            occupied.add((x // 26, y // 20))
            badge = self.overlay(x, y, 26, 20)
            badge.setBackgroundColor_(Cocoa.NSColor.colorWithSRGBRed_green_blue_alpha_(0.1, 0.22, 0.52, 1))
            field = label(13, Cocoa.NSFontWeightBold, 'whiteColor')
            field.setAlignment_(Cocoa.NSTextAlignmentCenter)
            field.setStringValue_(str(number))
            field.setFrame_(Cocoa.NSMakeRect(0, 2, 26, 17))
            badge.contentView().addSubview_(field)
            badge.orderFrontRegardless()
            self.badges.append(badge)

    def render(self):
        """Apply the latest state on AppKit's thread; full transcripts remain in Terminal."""

        if self.panel is None:
            return
        if self.badges and monotonic() >= self.badges_expire:
            self.show_badges([])
        if self.outline is not None and self.state != 'approval' and monotonic() >= self.outline_expires:
            self.hide_outline()
        with self.lock:
            state, message = self.state, self.message
        if (state, message) == self.shown:
            return
        self.shown = state, message
        title, symbol, tint = STATES.get(state, (state, 'circle', 'secondaryLabelColor'))
        self.heading.setStringValue_(title)
        image = Cocoa.NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, title)
        self.icon.setImage_(image.imageWithSymbolConfiguration_(
            Cocoa.NSImageSymbolConfiguration.configurationWithPointSize_weight_(15, Cocoa.NSFontWeightSemibold)) if image else None)
        self.icon.setContentTintColor_(getattr(Cocoa.NSColor, tint)())
        compact = ' '.join(message.split())
        self.detail.setStringValue_(compact if len(compact) <= 150 else compact[:147] + '…')
        self.detail.setHidden_(not compact)
        self.detail.setAccessibilityHelp_(message)
        wanted = {'Deny', 'Approve'} if state == 'approval' else {'Stop'} if state in {'working', 'thinking'} and self.on_stop else set()
        for button in self.buttons:
            button.setHidden_(button.title() not in wanted)
        asking = bool(wanted)
        # Clicks pass through to the app below except while buttons are shown.
        self.panel.setIgnoresMouseEvents_(not asking)
        self.layout(bool(compact), asking)
        self.panel.displayIfNeeded()

    def layout(self, has_detail, asking=False):
        """Size the panel to its text, growing upward from a fixed bottom edge."""

        text_x = PAD + ICON + 10
        text_width = self.width - text_x - PAD
        detail_height = (self.detail.cell().cellSizeForBounds_(Cocoa.NSMakeRect(0, 0, text_width, 1000)).height
                         if has_detail else 0)
        bottom = 14 + (BUTTONS if asking else 0)
        height = bottom + (detail_height + 4 if has_detail else 0) + 18 + 14
        frame = self.panel.frame()
        if frame.size.height != height:
            frame.size.height = height
            self.panel.setFrame_display_(frame, True)
            self.panel.invalidateShadow()
        top = height - 14 - 18
        self.icon.setFrame_(Cocoa.NSMakeRect(PAD, top, ICON, ICON))
        self.heading.setFrame_(Cocoa.NSMakeRect(text_x, top, text_width - 72, 18))
        self.brand.setFrame_(Cocoa.NSMakeRect(self.width - PAD - 72, top + 1, 72, 16))
        self.detail.setFrame_(Cocoa.NSMakeRect(text_x, bottom, text_width, detail_height))
        right = self.width - PAD
        for button in reversed([button for button in self.buttons if not button.isHidden()]):
            button.sizeToFit()
            size = button.frame().size
            right -= max(size.width, 84)
            button.setFrame_(Cocoa.NSMakeRect(right, 12, max(size.width, 84), size.height))
            right -= 8

    def pump(self):
        """Keep the panel responsive while the CLI waits for speech or approval."""

        if self.panel is not None:
            self.render()
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.date())
            # Nothing calls NSApp.run() here, so button clicks must be dispatched by hand.
            while (event := self.app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                    Cocoa.NSEventMaskAny, NSDate.distantPast(), NSDefaultRunLoopMode, True)) is not None:
                self.app.sendEvent_(event)

    def close(self):
        """Release the timer and panel on every session exit."""

        self.show_badges([])
        self.hide_outline()
        if self.timer is not None:
            self.timer.invalidate()
        if self.panel is not None:
            self.panel.close()
        self.timer = self.panel = None
