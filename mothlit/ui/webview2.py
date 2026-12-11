"""WebView2 tuning: less RAM and CPU, with nothing visible changing.

- `sleep(window)` / `wake(window)`: a hidden window stops rendering at once (a hidden form does not
  stop the WebView2 by itself: its animations kept the renderer and the GPU busy in the tray), then
  has its page suspended (timers and script frozen) and its memory trimmed; showing it resumes it.
"""

import logging
import sys
import threading

log = logging.getLogger(__name__)

# Seconds a window stays hidden before its page is suspended: calls still in flight (the answer
# to "minimize", a read that was already on its way) finish first.
SLEEP_AFTER_S = 10

_timers: dict[int, threading.Timer] = {}


def sleep(window) -> None:
    """Call right after hiding `window`: it stops rendering now and is suspended in a few seconds."""
    if sys.platform != "win32":
        return
    _cancel(window)
    _on_ui(window, _hide)
    timer = threading.Timer(SLEEP_AFTER_S, _on_ui, args=(window, _suspend))
    timer.daemon = True
    _timers[id(window)] = timer
    timer.start()


def wake(window) -> None:
    """Call right before showing `window` (showing it would resume the page anyway)."""
    if sys.platform != "win32":
        return
    _cancel(window)
    _on_ui(window, _resume)


def _cancel(window) -> None:
    timer = _timers.pop(id(window), None)
    if timer:
        timer.cancel()


def _on_ui(window, action) -> None:
    """Runs `action(core)` on the window's UI thread, if the WebView2 is ready."""
    try:
        from System import Action

        native = window.native
        if native is None or not native.IsHandleCreated:
            return

        def run():
            try:
                core = native.webview.CoreWebView2
                if core is not None:
                    action(core, native)
            except Exception:
                log.debug("WebView2 tuning unavailable", exc_info=True)

        native.BeginInvoke(Action(run))
    except Exception:
        log.debug("WebView2 tuning unavailable", exc_info=True)


def _controller(native):
    """The CoreWebView2Controller, which the WinForms control keeps private.

    Hiding the form does not reach it (a control inside a hidden form never gets VisibleChanged),
    so its IsVisible is set here directly.
    """
    from System.Reflection import BindingFlags

    control = native.webview
    field = control.GetType().GetField("_coreWebView2Controller", BindingFlags.NonPublic | BindingFlags.Instance)
    return field.GetValue(control) if field else None


def _hide(core, native) -> None:
    if native.Visible:  # shown again in the meantime
        return
    from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

    controller = _controller(native)
    if controller is not None:
        controller.IsVisible = False  # no more frames; the page sees document.hidden
    core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Low


def _suspend(core, native) -> None:
    controller = _controller(native)
    if not native.Visible and controller is not None and not controller.IsVisible and not core.IsSuspended:
        core.TrySuspendAsync()


def _resume(core, native) -> None:
    from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

    if core.IsSuspended:
        core.Resume()
    core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Normal
    controller = _controller(native)
    if controller is not None:
        controller.IsVisible = True
