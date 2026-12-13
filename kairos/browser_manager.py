"""
BrowserManager — CloakBrowser stealth Chromium driven by Playwright's async API.

Playwright runs on a dedicated worker thread with its own asyncio loop, so it
never conflicts with the main thread's event loop (rich/prompt_toolkit) and
actions can be raced against JavaScript dialogs.

Design:
  - Snapshots use Playwright's ``aria_snapshot(mode="ai")``: real ARIA roles and
    names, ``[ref=eN]`` handles (``f1eN`` inside iframes and after the page
    navigates), and iframe contents inline.
  - Every action returns the resulting page state. On the same URL only the
    changed snapshot lines are returned; after navigation, the full snapshot,
    or for a large page a card (its top, an outline, the saved file's path).
    ``search_page`` searches a fresh snapshot of the whole page, and
    ``snapshot(target=ref)`` reads one section.
  - Actions race against ``dialog`` events, so alert/confirm/prompt are reported
    to the agent instead of blocking or being silently dismissed.
  - Headless by default, always humanized (CloakBrowser human layer). Refs are
    resolved to element handles first, because CloakBrowser's humanized Locator
    methods cannot resolve ``aria-ref`` selectors; when its humanize engine
    cannot map a handle (iframes), the humanized page mouse/keyboard is used
    at the element's box instead.
  - Input is refused, with the blocker named, when the target is inert or
    covered (usually by an open dialog), instead of reporting success.
  - The browser launches lazily on the first browser tool call and relaunches
    if a human closes the window; a crashed tab is replaced on the next call.
  - Named profiles persist logins and pin a fingerprint seed per profile. They
    are shared with Claude Code's cloakbrowser MCP (cloak-mcp): same root, same
    seed file.
"""

import asyncio
import base64
import contextlib
import dataclasses
import json
import os
import random
import re
import tempfile
import threading
import time as _time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SNAPSHOT_MAX_CHARS = 15_000
ACTION_TIMEOUT_MS = 10_000
_REF = re.compile(r"^(f\d+)?e\d+$")
_HUMANIZE_MISS = "cloakbrowser humanize: cannot identify"
_BUFFER_LIMIT = 500
# Each key also costs fixed round trips, so the delays shrink 16x for typing about 4x faster overall.
_FAST_TYPING_DIVISOR = 16
_TYPING_TIMINGS = ("typing_delay", "typing_delay_spread", "typing_pause_range", "key_hold",
                   "shift_down_delay", "shift_up_delay", "mistype_delay_notice", "mistype_delay_correct")

# Snapshots longer than this come back as a card: the top of the page, an outline, and how to search.
LARGE_PAGE_CHARS = 8_000
_CARD_HEAD_CHARS = 4_000
_OUTLINE_LINES = 40
_OUTLINE_ROLE = re.compile(r"^\s*- (heading|table|grid|treegrid|list|listbox|combobox|form|search|navigation|main"
                           r"|region|tablist|dialog|alertdialog)\b")
_COUNTED_ROLE = re.compile(r"- (table|grid|treegrid|list|listbox|combobox)\b")
_ROW_ROLE = re.compile(r"^\s*- (row|listitem|option|treeitem)\b")
_FIND_CONTEXT = 3
_FIND_ROW_LINES = 40  # rows longer than this fall back to _FIND_CONTEXT lines around the match


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _clip(line: str, n: int = 300) -> str:
    return line[:n] + "…" if len(line) > n else line


_saved_snapshots = 0


def _save_snapshot(snap: str) -> Path:
    """Write the full snapshot to a temp file (the last 10 are kept), for agents that can read files."""
    global _saved_snapshots
    folder = Path(tempfile.gettempdir()) / "kairos-snapshots" / str(os.getpid())
    folder.mkdir(parents=True, exist_ok=True)
    _saved_snapshots += 1
    path = folder / f"page-{_saved_snapshots}.yml"
    path.write_text(snap, encoding="utf-8")
    (folder / f"page-{_saved_snapshots - 10}.yml").unlink(missing_ok=True)
    return path


def _outline(lines: List[str]) -> List[str]:
    """Headings, landmarks, forms, dropdowns, and tables/lists with their row counts."""
    out = []
    for i, line in enumerate(lines):
        if len(out) >= _OUTLINE_LINES:
            break
        if not _OUTLINE_ROLE.match(line):
            continue
        rows = 0
        if _COUNTED_ROLE.search(line):
            j = i + 1
            while j < len(lines) and _indent(lines[j]) > _indent(line):
                rows += bool(_ROW_ROLE.match(lines[j]))
                j += 1
        unit = "options" if re.search(r"- (combobox|listbox)\b", line) else "rows"
        out.append(_clip(line, 160) + (f" ({rows} {unit})" if rows else ""))
    return out


def _large_page_card(lines: List[str], snap: str) -> str:
    n = size = 0
    while n < len(lines) and size + len(lines[n]) + 1 <= _CARD_HEAD_CHARS:
        size += len(lines[n]) + 1
        n += 1
    head = "\n".join(lines[:n]) if n else _clip(lines[0], _CARD_HEAD_CHARS)
    structure = _outline(lines)
    return "\n".join([
        f"Snapshot (large page: {len(lines)} lines, {len(snap)} chars; only the top is shown):",
        head,
        f"… {len(lines) - max(n, 1)} more lines.",
        *(["", "Page outline:", *structure] if structure else []),
        "",
        "To read the rest, use browser_search_page (returns every match with its ref and context, plus the total "
        f"count) or browser_snapshot with target=<ref> for one section. Full snapshot saved to {_save_snapshot(snap)}",
    ])


def _truncate(snap: str) -> str:
    if len(snap) <= SNAPSHOT_MAX_CHARS:
        return snap
    return (snap[:SNAPSHOT_MAX_CHARS] + f"\n... [snapshot truncated: {len(snap) - SNAPSHOT_MAX_CHARS} more chars. "
            f"browser_search_page searches the whole page; full snapshot saved to {_save_snapshot(snap)}]")


def _is_long_text(text: str) -> bool:
    """More than 5 sentences, or over 500 characters (code and lists have few sentence ends)."""
    return len(text) > 500 or len(re.findall(r"[.!?]+(?:\s|$)", text)) > 5


@contextlib.contextmanager
def _fast_typing(page, text: str):
    """Humanized typing, about 4x faster for long text so an essay doesn't take minutes.
    CloakBrowser reads the page's config on every call, so swap in one with the
    typing timings scaled for the duration of this call."""
    human = getattr(page._impl_obj, "_cloak_human", None)
    if human is None or not _is_long_text(text):
        yield
        return
    cfg = human.cfg
    scale = lambda v: (tuple(n / _FAST_TYPING_DIVISOR for n in v) if isinstance(v, (tuple, list))
                     else v / _FAST_TYPING_DIVISOR)
    human.cfg = dataclasses.replace(cfg, **{k: scale(getattr(cfg, k)) for k in _TYPING_TIMINGS})
    try:
        yield
    finally:
        human.cfg = cfg

def _left_typos(value: Optional[str], text: str) -> bool:
    """The field holds the text plus stray letters/digits: deliberate typos CloakBrowser didn't undo. Its typo
    check reads the field ~200 ms after the wrong key and, if unchanged, assumes the page rejected the key;
    a field that applies typed text late always looks unchanged then. Masks add spaces or symbols instead."""
    if not isinstance(value, str) or len(value) <= len(text):
        return False
    i = 0
    for c in value:
        if i < len(text) and c == text[i]:
            i += 1
        elif not c.isalnum():
            return False
    return i == len(text)


@contextlib.contextmanager
def _no_typos(page):
    """Humanized typing with CloakBrowser's deliberate typos turned off, for the duration of this call."""
    human = getattr(page._impl_obj, "_cloak_human", None)
    if human is None:
        yield
        return
    cfg = human.cfg
    human.cfg = dataclasses.replace(cfg, mistype_chance=0.0)
    try:
        yield
    finally:
        human.cfg = cfg


# CloakBrowser's humanized scroll sends ~30 px wheel events with fixed delays, so reaching an element
# ~10,000 px away takes ~30 s, past the action timeout. For a target more than two viewports away,
# jump (like dragging the scrollbar) to about half a viewport short of it and let the wheel do the rest.
_JUMP_NEAR = """el => {
    const r = el.getBoundingClientRect(), vh = innerHeight;
    const mid = r.top + r.height / 2 - vh / 2;
    if (Math.abs(mid) <= 2 * vh) return;
    el.scrollIntoView({block: 'center', inline: 'nearest'});
    window.scrollBy(0, mid > 0 ? -vh / 2 : vh / 2);
}"""

# Can the element receive input? null = yes, or no clear evidence against it
# (no box). Custom checkboxes put a styled span over a hidden <input>, so a hit
# on the element's own <label> counts as a hit on the element.
_HIT_TEST = """el => {
    const dialogs = 'dialog, [role=dialog], [role=alertdialog]';
    const describe = n => {
        const role = n.getAttribute('role');
        const text = (n.getAttribute('aria-label') || n.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 60);
        return `<${n.tagName.toLowerCase()}${n.id ? '#' + n.id : ''}${role ? ' role=' + role : ''}>` + (text ? ` "${text}"` : '');
    };
    const inDialog = !!el.closest(dialogs);
    const hidden = el.closest('[inert]') || (el.parentElement && el.parentElement.closest('[aria-hidden="true"]'));
    if (hidden) return {inert: true, inDialog, blocker: describe(hidden)};
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return null;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return {offscreen: true};
    const root = el.getRootNode(), top = (root.elementFromPoint ? root : document).elementFromPoint(x, y);
    if (!top || top === el || el.contains(top)) return null;
    const label = top.closest('label');
    if ((label && label.control === el) || [...(el.labels || [])].some(l => l.contains(top))) return null;
    return {inDialog, blocker: describe(top.closest(dialogs) || top)};
}"""

# The app has rendered: no visible loading indicator, and the main landmark (or
# body) holds a visible interactive element. Pages with nothing interactive
# count as rendered 2.5 s after navigation once loaded, so they do not wait 8 s.
_RENDERED = """() => {
    const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 &&
        e.checkVisibility({opacityProperty: true, visibilityProperty: true}) && !e.closest('[aria-hidden="true"]'); };
    if ([...document.querySelectorAll('[role=progressbar]:not([aria-valuenow]), progress:not([value])')].some(shown)) return false;
    const root = document.querySelector('main, [role=main]') || document.body;
    const interactive = 'a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link], ' +
        '[role=textbox], [role=checkbox], [role=tab], [role=menuitem], [contenteditable=""], [contenteditable=true]';
    return (!!root && [...root.querySelectorAll(interactive)].some(shown)) ||
        (document.readyState === 'complete' && performance.now() > 2500);
}"""

_DIALOG_LINE = re.compile(r'^(\s*)- (?:dialog|alertdialog)(?: "((?:[^"\\]|\\.)*)")?.*?\[ref=(\w+)\]')
_NAMED_LINE = re.compile(r'^\s*- (button|heading) "((?:[^"\\]|\\.)*)".*?\[ref=(\w+)\]')
_CLOSE_NAME = re.compile(r"\b(close|dismiss|cancel)\b|^[×✕✖xX]$", re.I)


def open_dialog(snapshot: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """The last (topmost) dialog in an AI snapshot: (name, ref, close button ref or None).
    An unnamed dialog takes the name of its first heading."""
    found = None
    lines = snapshot.split("\n")
    for i, line in enumerate(lines):
        m = _DIALOG_LINE.match(line)
        if not m:
            continue
        name, close, indent = m.group(2) or "", None, len(m.group(1))
        for sub in lines[i + 1:]:
            if len(sub) - len(sub.lstrip()) <= indent:
                break
            n = _NAMED_LINE.match(sub)
            if n and n.group(1) == "heading" and not name:
                name = n.group(2)
            elif n and n.group(1) == "button" and not close and _CLOSE_NAME.search(n.group(2)):
                close = n.group(3)
        found = (name, m.group(3), close)
    return found

# Profile directories open in this process. Chromium cannot open one profile
# directory twice, so a second gateway conversation gets a clear error.
_open_profiles: set = set()
_open_profiles_lock = threading.Lock()


def profiles_root() -> Path:
    """cloak-mcp's profiles root, so Kairos and Claude Code share logins."""
    return Path(os.environ.get("CLOAKBROWSER_PROFILES_DIR") or "~/.cloak-browser-mcp/profiles").expanduser()


def _profile_in_use(profile_dir: Path) -> bool:
    """A running Chromium holds <profile>/lockfile open exclusively (Windows). Launching
    anyway hands off to that browser, which opens a stray window, then fails."""
    try:
        os.close(os.open(profile_dir / "lockfile", os.O_WRONLY))
    except PermissionError:
        return True
    except OSError:
        pass
    return False


class StaleRefError(Exception):
    pass


class CoveredError(Exception):
    """The target cannot receive input: it is inert, or another element is on top of it."""

    def __init__(self, ref: str, info: Dict[str, Any]):
        super().__init__(ref)
        self.ref, self.info = ref, info


class _Worker:
    """Thread hosting an asyncio loop and a persistent async Playwright instance."""

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self.pw = None
        self._current = None  # concurrent.futures.Future of the running call

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        ready = threading.Event()

        def run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            from playwright.async_api import async_playwright

            self.pw = self._loop.run_until_complete(async_playwright().start())
            ready.set()
            self._loop.run_forever()

        self._thread = threading.Thread(target=run, daemon=True, name="playwright-worker")
        self._thread.start()
        if not ready.wait(timeout=30):
            raise RuntimeError("Playwright worker failed to start")

    def run(self, coro_fn: Callable, timeout: float = 120):
        self.start()
        fut = asyncio.run_coroutine_threadsafe(coro_fn(), self._loop)
        self._current = fut
        try:
            return fut.result(timeout=timeout)
        except TimeoutError:
            fut.cancel()
            raise TimeoutError(f"Browser operation timed out after {timeout:.0f}s.")
        finally:
            self._current = None

    def cancel_current(self):
        fut = self._current
        if fut is not None:
            fut.cancel()

    def stop(self):
        if not (self._thread and self._thread.is_alive()):
            return

        async def shutdown():
            if self.pw:
                await self.pw.stop()

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(timeout=10)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._thread = None
        self.pw = None


class BrowserManager:
    """One humanized CloakBrowser session per agent, headless unless asked for a window."""

    def __init__(self, headless: bool = True):
        # Headless by default. browser_profile(headed=True) relaunches with a
        # window (e.g. for the user to log in); omitting headed returns here.
        self._default_headless = headless
        self._headless = headless
        self._worker = _Worker()
        self._lock = threading.Lock()
        self._browser = None
        self._context = None
        self._pages: List[Any] = []
        self._current = None
        self._new_tabs: List[Any] = []
        self._dialog = None
        self._modal_waiters: List[asyncio.Future] = []
        self._network: Dict[Any, List[Dict]] = {}
        self._last_snapshot: Optional[Tuple[Any, str, set]] = None
        self._modal: Optional[Tuple[str, str, Optional[str], bool]] = None  # open dialog in the last snapshot
        self._profile_dir: Optional[Path] = None
        self._proxy: Optional[str] = None
        self._closing: set = set()  # closes of launches that finished after a cancel

    # ------------------------------------------------------------------
    #  Public state
    # ------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._context is not None

    @property
    def profile_name(self) -> Optional[str]:
        return self._profile_dir.name if self._profile_dir else None

    def cancel_active_operation(self) -> None:
        """Agent hard stop: cancel the in-flight browser call."""
        self._worker.cancel_current()

    def _run(self, coro_fn: Callable, timeout: float = 120):
        with self._lock:
            return self._worker.run(coro_fn, timeout)

    # ------------------------------------------------------------------
    #  Launch / close
    # ------------------------------------------------------------------

    @staticmethod
    def _cloak():
        try:
            from cloakbrowser import build_args, ensure_binary
            from cloakbrowser.browser import IGNORE_DEFAULT_ARGS
            from cloakbrowser.human import patch_context_async
            from cloakbrowser.human.config import resolve_config
        except ImportError as exc:
            raise ImportError(
                "CloakBrowser with its humanize layer is required: pip install --upgrade cloakbrowser"
            ) from exc
        return build_args, ensure_binary, IGNORE_DEFAULT_ARGS, patch_context_async, resolve_config

    def _profile_seed(self, profile_dir: Path) -> int:
        """Each profile keeps one fingerprint seed so a logged-in identity is always the same device."""
        meta = profile_dir / ".cloak-mcp.json"  # cloak-mcp's file, so both tools present the same device
        try:
            seed = json.loads(meta.read_text(encoding="utf-8"))["seed"]
            if isinstance(seed, int):
                return seed
        except Exception:
            pass
        seed = random.randint(1, 2**31 - 1)
        profile_dir.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({"seed": seed}, indent=2), encoding="utf-8")
        return seed

    def _close_later(self, opened) -> None:
        """Close a browser or context in the background (also from a cancelled call)."""
        async def close():
            try:
                await opened.close()
            except Exception:
                pass

        closing = asyncio.ensure_future(close())
        self._closing.add(closing)  # asyncio keeps only weak references to tasks
        closing.add_done_callback(self._closing.discard)

    async def _launch(self, start):
        """Await a browser launch. If this call is cancelled meanwhile, the
        launch still finishes in Playwright; close what it opens then."""
        task = asyncio.ensure_future(start)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            def discard(t):
                if not t.cancelled() and t.exception() is None:
                    self._close_later(t.result())

            task.add_done_callback(discard)
            raise

    async def _ensure(self):
        if self._context is not None:
            return self._context
        build_args, ensure_binary, ignore_args, patch_context_async, resolve_config = self._cloak()
        pw = self._worker.pw
        extra = []
        if self._profile_dir:
            extra.append(f"--fingerprint={self._profile_seed(self._profile_dir)}")
        kwargs: Dict[str, Any] = {
            "headless": self._headless,
            "executable_path": ensure_binary(),
            "ignore_default_args": list(ignore_args),
            "args": build_args(stealth_args=True, extra_args=extra, headless=self._headless),
            "viewport": {"width": 1280, "height": 720},
        }
        if os.name == "nt":
            # CloakBrowser and Playwright both pass --no-sandbox (needed in Linux containers), which turns
            # off Chromium's process sandbox and shows an "unsupported command-line flag" bar. On Windows
            # the sandbox works with CloakBrowser's binary and leaves the fingerprint unchanged.
            kwargs["args"] = [a for a in kwargs["args"] if a != "--no-sandbox"]
            kwargs["chromium_sandbox"] = True
        if self._proxy:
            kwargs["proxy"] = {"server": self._proxy}

        key = str(self._profile_dir.resolve()) if self._profile_dir else None
        if key:
            with _open_profiles_lock:
                if key in _open_profiles:
                    raise RuntimeError(
                        f"Profile '{self._profile_dir.name}' is already open in another Kairos browser "
                        "(another conversation). Close it there, or use a different profile."
                    )
                _open_profiles.add(key)
        browser = ctx = None
        try:
            if key:
                in_use = (f"Profile '{self._profile_dir.name}' is in use by another browser (such as Claude Code's "
                          "cloakbrowser MCP). Close it there, or use a different profile.")
                if _profile_in_use(self._profile_dir):
                    raise RuntimeError(in_use)
                try:
                    ctx = await self._launch(pw.chromium.launch_persistent_context(str(self._profile_dir), **kwargs))
                except Exception as e:
                    if "existing browser session" in str(e):
                        raise RuntimeError(in_use)
                    raise RuntimeError(
                        f"Could not open profile '{self._profile_dir.name}' (it may be open in another "
                        f"browser window): {str(e).splitlines()[0]}"
                    )
            else:
                viewport = kwargs.pop("viewport")
                proxy = kwargs.pop("proxy", None)
                browser = await self._launch(pw.chromium.launch(**kwargs))
                ctx = await browser.new_context(viewport=viewport, **({"proxy": proxy} if proxy else {}))
            patch_context_async(ctx, resolve_config("default", None))
            ctx.on("page", self._on_new_page)
            ctx.on("close", lambda _ctx: self._reset() if self._context is ctx else None)
        except BaseException:
            # Also on Esc or the call timeout (CancelledError): otherwise the
            # profile stays locked for the rest of the process.
            if key:
                with _open_profiles_lock:
                    _open_profiles.discard(key)
            for opened in (ctx, browser):
                if opened is not None:
                    self._close_later(opened)
            raise

        self._browser = browser
        self._context = ctx
        for p in ctx.pages:
            self._attach(p)
        self._current = self._pages[0] if self._pages else None
        return ctx

    def _on_new_page(self, page):
        self._attach(page)
        self._new_tabs.append(page)

    def _attach(self, page):
        if page in self._pages:
            return
        self._pages.append(page)
        network: List[Dict] = []
        self._network[page] = network

        def push(buf, item):
            buf.append(item)
            if len(buf) > _BUFFER_LIMIT:
                del buf[0]

        by_request: Dict[Any, Dict] = {}

        def on_request(req):
            entry = {"method": req.method, "url": req.url, "type": req.resource_type, "status": None,
                     "request_headers": req.headers, "response_headers": None,
                     "duration_ms": None, "failure": None, "time": _time.strftime("%H:%M:%S")}
            by_request[req] = entry
            push(network, entry)

        def on_response(resp):
            entry = by_request.get(resp.request)
            if entry:
                entry["status"] = resp.status
                entry["response_headers"] = resp.headers

        def on_finished(req):
            entry = by_request.pop(req, None)
            end = (req.timing or {}).get("responseEnd", -1)
            if entry and end and end > 0:
                entry["duration_ms"] = round(end)

        def on_failed(req):
            entry = by_request.pop(req, None)
            if entry:
                entry["failure"] = req.failure or "failed"

        def on_dialog(dialog):
            self._dialog = dialog
            self._notify_modal()

        def on_close(_page):
            if page in self._pages:
                self._pages.remove(page)
            if page in self._new_tabs:
                self._new_tabs.remove(page)
            if self._current is page:
                self._current = self._pages[-1] if self._pages else None

        def on_crash(_page):
            # A crashed tab is not closed and fails every call; drop it so the next call opens a fresh one.
            on_close(_page)
            self._close_later(page)

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfinished", on_finished)
        page.on("requestfailed", on_failed)
        page.on("dialog", on_dialog)
        page.on("close", on_close)
        page.on("crash", on_crash)

    def _notify_modal(self):
        for fut in self._modal_waiters:
            if not fut.done():
                fut.set_result(True)
        self._modal_waiters.clear()

    def _reset(self):
        if self._profile_dir:
            with _open_profiles_lock:
                _open_profiles.discard(str(self._profile_dir.resolve()))
        self._browser = None
        self._context = None
        self._pages = []
        self._current = None
        self._new_tabs = []
        self._dialog = None
        self._network = {}
        self._last_snapshot = None
        self._modal = None

    async def _page(self):
        ctx = await self._ensure()
        if self._current is None or self._current.is_closed():
            self._current = next((p for p in self._pages if not p.is_closed()), None) or await ctx.new_page()
            if self._current in self._new_tabs:
                self._new_tabs.remove(self._current)
        return self._current

    async def _close(self):
        ctx, browser = self._context, self._browser
        self._reset()
        for closer in (ctx, browser):
            if closer is not None:
                try:
                    await closer.close()
                except Exception:
                    pass

    def close(self) -> str:
        if not self.is_open:
            self._worker.stop()
            return "No browser is running."
        try:
            self._run(self._close, timeout=30)
        finally:
            self._worker.stop()
        return "Browser closed."

    def profile(self, action: str, name: Optional[str] = None, proxy: Optional[str] = None,
                headed: Optional[bool] = None) -> str:
        """list | use <name> | ephemeral. use/ephemeral relaunch the browser,
        with a window if headed is True; None means the default (headless)."""
        if action == "list":
            root = profiles_root()
            names = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
            active = (self.profile_name or "(ephemeral)") + (
                (", headless" if self._headless else ", headed") if self.is_open else "")
            listing = "\n".join(f"  {n}" for n in names) or "  (none)"
            return f"Active: {active}\nProfiles in {root}:\n{listing}"
        if action not in ("use", "ephemeral"):
            raise ValueError("action must be list, use or ephemeral")
        if action == "use":
            if not name or not re.fullmatch(r"[\w-]+", name):
                raise ValueError("use needs a profile name of letters, digits, _ or -")
            target = profiles_root() / name
        else:
            target = None

        async def relaunch():
            await self._close()
            self._profile_dir = target
            self._proxy = proxy
            self._headless = self._default_headless if headed is None else not headed
            await self._page()
            label = f"profile '{name}'" if target else "an ephemeral profile"
            mode = "headless" if self._headless else "headed"
            return f"Relaunched {mode} in {label}.\n\n{await self._state('page')}"

        return self._run(relaunch)

    # ------------------------------------------------------------------
    #  Snapshot and page state
    # ------------------------------------------------------------------

    async def _snapshot_text(self, page, mode: str) -> str:
        snap = await page.aria_snapshot(mode="ai", timeout=10_000)
        dialog = open_dialog(snap)
        if dialog:
            try:
                modal = await page.evaluate("() => [...document.querySelectorAll('[aria-modal=\"true\"], dialog:modal')]"
                                            ".some(e => e.checkVisibility())")
            except Exception:
                modal = False
            self._modal = (*dialog, bool(modal))
        lines = snap.split("\n")
        keys = {line.strip() for line in lines}  # ignore re-indentation from inserted wrappers
        prev = self._last_snapshot
        self._last_snapshot = (page, page.url, keys)
        if mode == "diff" and prev and prev[0] is page and prev[1] == page.url:
            added = [line for line in lines if line.strip() not in prev[2]]
            removed = len(prev[2] - keys)
            if not added and not removed:
                return "Snapshot: unchanged since the last one."
            diff = "\n".join(added)
            if len(diff) < SNAPSHOT_MAX_CHARS // 2:
                return (f"Snapshot changes (new or updated lines; {removed} lines gone; unchanged parts "
                        f"omitted, browser_snapshot shows the full page):\n{diff}")
        if mode != "full" and len(snap) > LARGE_PAGE_CHARS:
            return _large_page_card(lines, snap)
        return f"Snapshot:\n{_truncate(snap)}"

    async def _state(self, mode: str = "full") -> str:
        page = self._current
        self._modal = None
        if page is None or page.is_closed():
            return "No open page."
        lines = []
        opened = [p for p in self._new_tabs if not p.is_closed()]
        if opened:
            # Match the old behavior: follow a tab the action opened.
            self._current = page = opened[-1]
            lines.append(f"New tab opened by the page; switched to it: {page.url}")
            self._new_tabs = []
        if len(self._pages) > 1:
            lines.append(f"Tabs: {len(self._pages)} open, current is [{self._pages.index(page)}]")
        if self._dialog is not None:
            d = self._dialog
            lines.append(f'Dialog: {d.type} "{d.message[:300]}" is blocking the page. '
                         "Call browser_handle_dialog before anything else.")
            return "\n".join([f"Page URL: {page.url}"] + lines)
        try:
            title = await page.title()
        except Exception:
            title = ""
        lines = [f"Page URL: {page.url}", f"Page title: {title}"] + lines
        if mode != "none":
            try:
                lines.append(await self._snapshot_text(page, mode))
            except Exception as e:
                lines.append(f"(snapshot unavailable: {str(e).splitlines()[0]})")
        if self._modal:
            # Explains why the page behind looks nameless or ignores input.
            name, ref, close, inert = self._modal
            lines.insert(0, "Dialog open: " + (f'"{name}" ' if name else "") + f"[ref={ref}]"
                         + (f" (Close: [ref={close}])" if close else "") + "."
                         + (" The page behind it is inert." if inert else ""))
        return "\n".join(lines)

    def snapshot(self, target: Optional[str] = None, depth: Optional[int] = None) -> str:
        """The whole page, or with target/depth one section. A section doesn't replace the diff baseline."""
        async def do():
            page = await self._page()
            if not (target or depth):
                return await self._state("full")
            self._raise_if_dialog()
            try:
                if target and _REF.match(target) and await page.locator(f"aria-ref={target}").count() == 0:
                    raise StaleRefError(target)
                loc = page.locator(f"aria-ref={target}" if _REF.match(target) else target) if target else page
                snap = await loc.aria_snapshot(mode="ai", depth=depth, timeout=10_000)
                if target:  # aria-ref resolves against the last snapshot taken: make it the whole page again
                    await page.aria_snapshot(mode="ai", timeout=10_000)
            except Exception as e:
                if target and _REF.match(target) and not isinstance(e, StaleRefError) and "aria-ref" in str(e):
                    e = StaleRefError(target)  # unknown frame prefix
                why = self._explain(e, target).replace(" Use a ref from the fresh snapshot below.",
                                                       " Get a current ref from browser_search_page or browser_snapshot.")
                raise RuntimeError(why) from None
            what = ", ".join(x for x in (target and f"element {target}", depth and f"depth {depth}") if x)
            return f"Page URL: {page.url}\nSnapshot ({what}):\n{_truncate(snap)}"

        return self._run(do)

    def _raise_if_dialog(self):
        if self._dialog is not None:
            raise RuntimeError(f'A {self._dialog.type} dialog is open ("{self._dialog.message[:200]}"). '
                               "Call browser_handle_dialog first.")

    # ------------------------------------------------------------------
    #  Action plumbing
    # ------------------------------------------------------------------

    @staticmethod
    def _explain(e: Exception, ref: Optional[str], modal: Optional[Tuple] = None) -> str:
        if isinstance(e, StaleRefError):
            return (f"Ref {ref} no longer exists: the page changed since the last snapshot. "
                    "Use a ref from the fresh snapshot below.")
        if isinstance(e, CoveredError):
            if modal and not e.info.get("inDialog"):
                name, dialog_ref, close = modal[:3]
                what = f'an open dialog "{name}"' if name else f"an open dialog [ref={dialog_ref}]"
                return (f"Target {e.ref} is covered by {what}; close it first"
                        + (f" (Close button: {close})." if close else "."))
            if e.info.get("inert"):
                return (f"Target {e.ref} is inert (inside {e.info['blocker']}, which is inert or aria-hidden) "
                        "and cannot receive input.")
            return f"Target {e.ref} is covered by {e.info['blocker']}; close or move it first."
        first = (str(e).splitlines() or [type(e).__name__])[0]
        if "Timeout" in first:
            return f"{first} The element may be hidden, covered, or not rendered yet; check the snapshot below."
        return first

    async def _act(self, fn: Callable, ref: Optional[str] = None, mode: str = "diff") -> str:
        """Run an action raced against dialogs, then report the resulting page state."""
        page = await self._page()
        self._raise_if_dialog()
        modal = asyncio.get_running_loop().create_future()
        self._modal_waiters.append(modal)
        url = page.url
        work = asyncio.ensure_future(fn(page))
        try:
            done, _ = await asyncio.wait({work, modal}, return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                summary = work.result()
                await self._settle(self._current or page)
                if (self._current or page).url != url:  # the action navigated: let the app render
                    await self._await_render(self._current or page)
            else:
                # The action keeps running behind the dialog; it finishes once the dialog is handled.
                work.add_done_callback(lambda t: t.cancelled() or t.exception())
                summary = "The action opened a dialog."
            return f"{summary}\n\n{await self._state(mode)}"
        except asyncio.CancelledError:
            work.cancel()
            raise
        except Exception as e:
            state = await self._state("page")  # first: it finds the open dialog the explanation names
            raise RuntimeError(f"{self._explain(e, ref, self._modal)}\n\n{state}") from None
        finally:
            if modal in self._modal_waiters:
                self._modal_waiters.remove(modal)

    @staticmethod
    async def _settle(page):
        """Let a navigation triggered by the action commit and reach DOMContentLoaded."""
        await asyncio.sleep(0.4)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except Exception:
            pass

    async def _await_render(self, page, timeout: float = 8.0):
        """After DOMContentLoaded, wait (never fail) until the app has rendered (see _RENDERED).
        No networkidle: consoles like Google Cloud never go idle."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline and self._dialog is None:  # page scripts are frozen while alert() is open
            try:
                if await asyncio.wait_for(page.evaluate(_RENDERED), 2):
                    return
            except Exception:
                pass  # navigating, or the document is being replaced
            await asyncio.sleep(0.2)

    @staticmethod
    async def _value(h) -> Optional[str]:
        try:
            return await h.evaluate("el => el.isContentEditable ? el.textContent : el.value")
        except Exception:
            return None

    async def _settled_value(self, h, text: str, before: Optional[str]) -> Optional[str]:
        """Wait up to 1.5 s for the field to show the typed text (some apply it late), so the diff is not a
        false 'unchanged'. A value with stray typos only counts once it differs from `before` (the value
        before typing): a late field still shows the old one for a while."""
        value = None
        for _ in range(15):
            value = await self._value(h)
            if not isinstance(value, str) or text in value or (value != before and _left_typos(value, text)):
                return value
            await asyncio.sleep(0.1)
        return value

    async def _guard(self, h, ref: str, poll: float = 1.2):
        """Refuse input to an element that cannot receive it (inert, or covered, usually by a
        dialog): the events would land elsewhere and the action would look successful. A cover is
        polled for `poll` seconds first, so animations and transient overlays are not refused."""
        loop = asyncio.get_running_loop()
        deadline, scrolled = loop.time() + poll, False
        while True:
            info = await h.evaluate(_HIT_TEST)
            if info is None:
                return
            if not scrolled and not info.get("inert"):
                # Out of view or clipped: bring it into view (humanized wheel) and test again.
                scrolled = True
                try:
                    if info.get("offscreen"):
                        await h.evaluate(_JUMP_NEAR)
                    await self._humanized(lambda: h.scroll_into_view_if_needed(timeout=2_000),
                                          lambda: h.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})"))
                except Exception:
                    pass
                deadline = loop.time() + poll
                continue
            if info.get("offscreen"):
                return  # cannot test it; the action itself reports what happens
            if loop.time() >= deadline:
                raise CoveredError(ref, info)
            await asyncio.sleep(0.15)

    async def _input_handle(self, page, ref: str):
        """The ref's element, checked to be able to receive input."""
        h = await self._handle(page, ref)
        await self._guard(h, ref)
        return h

    @staticmethod
    async def _handle(page, ref: str):
        loc = page.locator(f"aria-ref={ref}") if _REF.match(ref) else page.locator(ref)
        if _REF.match(ref):
            try:
                count = await loc.count()
            except Exception:  # unknown frame prefix
                count = 0
            if count == 0:
                raise StaleRefError(ref)
        handle = await loc.first.element_handle(timeout=ACTION_TIMEOUT_MS)
        if handle is None:
            raise StaleRefError(ref)
        return handle

    @staticmethod
    async def _center(handle) -> Tuple[float, float]:
        await handle.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
        box = await handle.bounding_box()
        if not box:
            raise RuntimeError("Element has no visible box (hidden or detached).")
        jitter = lambda size: (random.random() - 0.5) * min(size * 0.3, 10)
        return box["x"] + box["width"] / 2 + jitter(box["width"]), box["y"] + box["height"] / 2 + jitter(box["height"])

    @staticmethod
    async def _humanized(action: Callable, fallback: Callable):
        """Prefer CloakBrowser's humanized handle action; when its engine cannot map the
        element (e.g. inside iframes), use the humanized page mouse/keyboard instead."""
        try:
            return await action()
        except Exception as e:
            if _HUMANIZE_MISS not in str(e):
                raise
            return await fallback()

    async def _click(self, page, ref: str, button: str = "left", double: bool = False):
        h = await self._input_handle(page, ref)

        async def native():
            if double:
                await h.dblclick(button=button, timeout=ACTION_TIMEOUT_MS)
            else:
                await h.click(button=button, timeout=ACTION_TIMEOUT_MS)

        async def by_mouse():
            x, y = await self._center(h)
            await page.mouse.click(x, y, button=button, click_count=2 if double else 1)

        await self._humanized(native, by_mouse)

    async def _type(self, page, ref: str, text: str):
        h = await self._input_handle(page, ref)

        async def by_keyboard():
            x, y = await self._center(h)
            await page.mouse.click(x, y)
            await page.keyboard.press("ControlOrMeta+A")
            await page.keyboard.press("Backspace")
            await page.keyboard.type(text)

        fill = lambda: h.fill(text, timeout=ACTION_TIMEOUT_MS)
        before = await self._value(h)
        with _fast_typing(page, text):
            await self._humanized(fill, by_keyboard)
        value = await self._settled_value(h, text, before)
        if _left_typos(value, text):
            with _fast_typing(page, text), _no_typos(page):  # retype once, like a person fixing it
                await self._humanized(fill, by_keyboard)
            await self._settled_value(h, text, value)

    # ------------------------------------------------------------------
    #  Actions
    # ------------------------------------------------------------------

    def navigate(self, url: str) -> str:
        async def go(page):
            self._network.get(page, []).clear()
            if url == "back":
                await page.go_back(wait_until="domcontentloaded", timeout=60_000)
            elif url == "forward":
                await page.go_forward(wait_until="domcontentloaded", timeout=60_000)
            elif url == "reload":
                await page.reload(wait_until="domcontentloaded", timeout=60_000)
            else:
                await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            await self._await_render(page)
            return f"Navigated ({url})."

        return self._run(lambda: self._act(go, mode="page"))

    def click(self, ref: Optional[str] = None, button: str = "left", double: bool = False,
              x: Optional[float] = None, y: Optional[float] = None) -> str:
        async def do(page):
            if ref:
                await self._click(page, ref, button, double)
                return f"Clicked {ref}."
            if x is None or y is None:
                raise ValueError("Pass a ref, or x and y.")
            await page.mouse.click(x, y, button=button, click_count=2 if double else 1)
            return f"Clicked at ({x}, {y})."

        return self._run(lambda: self._act(do, ref))

    def type(self, ref: str, text: str, submit: bool = False) -> str:
        async def do(page):
            await self._type(page, ref, text)
            if submit:
                await page.keyboard.press("Enter")
            return f"Typed into {ref}{' and pressed Enter' if submit else ''}."

        # Humanized typing runs at human speed, so long text needs more time.
        return self._run(lambda: self._act(do, ref), timeout=120 + len(text) * 0.5)

    def fill_form(self, fields: List[Dict[str, str]]) -> str:
        async def do(page):
            for f in fields:
                ref, kind, value = f["ref"], f.get("type", "textbox"), str(f["value"])
                if kind == "textbox":
                    await self._type(page, ref, value)
                elif kind == "combobox":
                    await (await self._input_handle(page, ref)).select_option(value, timeout=ACTION_TIMEOUT_MS)
                elif kind in ("checkbox", "radio"):
                    await (await self._input_handle(page, ref)).set_checked(value.lower() == "true", timeout=ACTION_TIMEOUT_MS)
                else:
                    raise ValueError(f"Unknown field type {kind!r}")
            return f"Filled {len(fields)} field(s)."

        chars = sum(len(str(f.get("value", ""))) for f in fields)
        return self._run(lambda: self._act(do), timeout=120 + chars * 0.5)

    def select(self, ref: str, values: List[str]) -> str:
        async def do(page):
            picked = await (await self._input_handle(page, ref)).select_option(values, timeout=ACTION_TIMEOUT_MS)
            return f"Selected {', '.join(picked)}."

        return self._run(lambda: self._act(do, ref))

    def hover(self, ref: str) -> str:
        async def do(page):
            h = await self._input_handle(page, ref)

            async def by_mouse():
                x, y = await self._center(h)
                await page.mouse.move(x, y)

            await self._humanized(lambda: h.hover(timeout=ACTION_TIMEOUT_MS), by_mouse)
            return f"Hovered {ref}."

        return self._run(lambda: self._act(do, ref))

    def drag(self, from_ref: Optional[str] = None, to_ref: Optional[str] = None,
             x1: Optional[float] = None, y1: Optional[float] = None,
             x2: Optional[float] = None, y2: Optional[float] = None) -> str:
        async def do(page):
            if from_ref and to_ref:
                start = await self._center(await self._input_handle(page, from_ref))
                end = await self._center(await self._input_handle(page, to_ref))
            elif None not in (x1, y1, x2, y2):
                start, end = (x1, y1), (x2, y2)
            else:
                raise ValueError("Pass from_ref and to_ref, or x1, y1, x2, y2.")
            await page.mouse.move(*start)
            await page.mouse.down()
            await page.mouse.move(*end, steps=12)
            await page.mouse.up()
            return "Dragged."

        return self._run(lambda: self._act(do, from_ref))

    def press_key(self, key: str) -> str:
        async def do(page):
            await page.keyboard.press(key)
            return f"Pressed {key}."

        return self._run(lambda: self._act(do))

    def scroll(self, direction: str = "down", pages: float = 1.0, ref: Optional[str] = None) -> str:
        async def do(page):
            if ref:
                await page.mouse.move(*(await self._center(await self._handle(page, ref))))
            height = (page.viewport_size or {"height": 720})["height"]
            dy = height * pages * (-1 if direction == "up" else 1)
            await page.mouse.wheel(0, dy)
            return f"Scrolled {direction} {pages} page(s)."

        return self._run(lambda: self._act(do, ref))

    def wait_for(self, text: Optional[str] = None, text_gone: Optional[str] = None,
                 seconds: Optional[float] = None, timeout: float = 30) -> str:
        async def do(page):
            if seconds:
                await asyncio.sleep(min(float(seconds), 60))
            if text:
                await page.get_by_text(text).first.wait_for(state="visible", timeout=timeout * 1000)
            if text_gone:
                await page.get_by_text(text_gone).first.wait_for(state="hidden", timeout=timeout * 1000)
            if not (seconds or text or text_gone):
                raise ValueError("Pass text, text_gone, or seconds.")
            return "Wait finished."

        return self._run(lambda: self._act(do), timeout=timeout + 70)

    def evaluate(self, expression: str, ref: Optional[str] = None) -> str:
        async def do(page):
            if ref:
                result = await (await self._handle(page, ref)).evaluate(expression)
            else:
                result = await page.evaluate(expression)
            text = result if isinstance(result, str) else json.dumps(result, indent=2, default=str)
            return f"Result:\n{text}"

        return self._run(lambda: self._act(do, ref, mode="none"))

    def handle_dialog(self, accept: bool, prompt_text: Optional[str] = None) -> str:
        async def do():
            d = self._dialog
            if d is None:
                return "No dialog is open."
            self._dialog = None
            try:
                if accept:
                    await (d.accept(prompt_text) if prompt_text is not None else d.accept())
                else:
                    await d.dismiss()
            except Exception:
                pass
            await self._settle(self._current)
            return f"{'Accepted' if accept else 'Dismissed'} {d.type} dialog.\n\n{await self._state('diff')}"

        return self._run(do)

    def tabs(self, action: str = "list", index: Optional[int] = None, url: Optional[str] = None) -> str:
        async def do():
            ctx = await self._ensure()
            await self._page()
            if action == "new":
                page = await ctx.new_page()
                if page in self._new_tabs:
                    self._new_tabs.remove(page)
                self._current = page
                if url:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    await self._await_render(page)
            elif action == "select":
                if index is None or not 0 <= index < len(self._pages):
                    raise ValueError(f"No tab at index {index}; {len(self._pages)} open.")
                self._current = self._pages[index]
                await self._current.bring_to_front()
            elif action == "close":
                target = self._current if index is None else (self._pages[index] if 0 <= index < len(self._pages) else None)
                if target is None:
                    raise ValueError(f"No tab at index {index}.")
                await target.close()
                await self._page()
            elif action != "list":
                raise ValueError("action must be list, new, select or close")
            listing = "\n".join(f"{'*' if p is self._current else ' '} [{i}] {p.url}" for i, p in enumerate(self._pages))
            return f"{listing}\n\n{await self._state('none' if action == 'list' else 'page')}"

        return self._run(do)

    def screenshot(self, full_page: bool = False, ref: Optional[str] = None) -> Tuple[Optional[bytes], str, Optional[str]]:
        async def do():
            page = await self._page()
            if ref:
                return await (await self._handle(page, ref)).screenshot(type="png"), page.url
            return await page.screenshot(full_page=full_page, type="png"), page.url

        try:
            png, url = self._run(do)
        except Exception as e:
            return None, f"Screenshot failed: {str(e).splitlines()[0]}", None
        folder = Path("~/.kairos/screenshots").expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        # Microseconds: screenshots taken within one second must not overwrite each other.
        path = folder / f"screenshot_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
        path.write_bytes(png)
        data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        return png, f"Screenshot captured ({len(png) / 1024:.0f} KB) — {url}\nSaved to: {path}", data_url

    def search_page(self, pattern: str, regex: bool = False, case_sensitive: bool = False, max_results: int = 20) -> str:
        """Search a fresh AI snapshot of the whole page, line by line. Each match is shown with a few lines
        around it under its ancestor path, so a table cell reads as table > row > cell with refs.
        Ported from Playwright MCP's browser_find (Apache-2.0, Microsoft) via cloak-mcp."""
        flags = 0 if case_sensitive else re.IGNORECASE
        if regex:
            m = re.fullmatch(r"/(.*)/([a-z]*)", pattern, re.S)  # accept the JS /x/i form too
            if m:
                pattern, flags = m.group(1), flags | (re.IGNORECASE if "i" in m.group(2) else 0)
            try:
                rx = re.compile(pattern, flags)
            except re.error as e:
                raise ValueError(f"Invalid regular expression: {e}") from None
        else:
            rx = re.compile(re.escape(pattern), flags)

        async def do():
            page = await self._page()
            self._raise_if_dialog()
            return page.url, (await page.aria_snapshot(mode="ai", timeout=10_000)).split("\n")

        url, lines = self._run(do)
        indents = [_indent(line) for line in lines]

        def ancestors(index: int) -> List[int]:
            out, indent = [], indents[index]
            for i in range(index - 1, -1, -1):
                if indent <= 0:
                    break
                if lines[i].strip() and indents[i] < indent:
                    out.append(i)
                    indent = indents[i]
            return out[::-1]

        matched = [i for i, line in enumerate(lines) if rx.search(line)]
        note = ""
        if not matched and not regex and "|" in pattern:
            # Models often write alternations without regex=true: search for each part instead.
            parts = [p.strip() for p in pattern.split("|") if p.strip()]
            rx = re.compile("|".join(map(re.escape, parts)), flags)
            matched = [i for i, line in enumerate(lines) if rx.search(line)]
            note = (f'No literal match for "{pattern}"; showing lines matching any of '
                    + ", ".join(f'"{p}"' for p in parts) + " (regex=true searches with a regular expression).\n")
        if not matched:
            return (f'Page URL: {url}\nNo matches for "{pattern}". Collapsed content (closed <details>, accordions, '
                    "menus) is not in the snapshot: expand it and search again.")
        shown = matched[:max_results]

        def context(m: int) -> Tuple[int, int]:
            """The whole table row / list item holding the match (with its own buttons), else a few lines around it."""
            for r in [m, *reversed(ancestors(m))]:
                if _ROW_ROLE.match(lines[r]):
                    end = r
                    while end + 1 < len(lines) and indents[end + 1] > indents[r]:
                        end += 1
                    if end - r < _FIND_ROW_LINES:
                        return r, end
                    break
            return max(0, m - _FIND_CONTEXT), min(len(lines) - 1, m + _FIND_CONTEXT)

        windows: List[List[int]] = []
        for m in shown:
            start, end = context(m)
            if windows and start <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], end)
            else:
                windows.append([start, end])
        on_path = {i for m in shown for i in (m, *ancestors(m))}
        is_match = set(shown)

        def render(i: int) -> str:
            line = lines[i]
            if len(line) <= 300 or i not in is_match:
                return _clip(line)
            pos = max(0, rx.search(line).start() - 120)
            return f"{line[:indents[i]]}…{line[pos:pos + 300]}…"

        snippets = []
        for start, end in windows:
            idx = ancestors(start) + list(range(start, end + 1))
            out = []
            for k, index in enumerate(idx):
                if k and index > idx[k - 1] + 1 and index not in on_path and idx[k - 1] not in on_path:
                    out.append(" " * indents[index] + "...")
                out.append(render(index))
            snippets.append("\n".join(out))
        word = "match" if len(matched) == 1 else "matches"
        header = note + (f'Found {len(matched)} {word} for "{pattern}" (showing the first {len(shown)}; raise max_results '
                  "for more):" if len(shown) < len(matched) else f'Found {len(matched)} {word} for "{pattern}":')
        body = _truncate("\n\n----\n\n".join(snippets))
        return f"Page URL: {url}\n{header}\n\n{body}"

    # ------------------------------------------------------------------
    #  Console and network
    # ------------------------------------------------------------------

    async def _console_replay(self, page) -> List[Dict]:
        """CloakBrowser suppresses the live console stream (Runtime.enable is a bot signal),
        but enabling Runtime briefly makes Chrome replay the current document's console
        messages and uncaught exceptions. Enable, collect, disable."""
        session = await page.context.new_cdp_session(page)
        msgs: List[Dict] = []

        def where(stack):
            frame = ((stack or {}).get("callFrames") or [{}])[0]
            return frame.get("url", ""), frame.get("lineNumber", 0) + 1, frame.get("columnNumber", 0) + 1

        def on_console(p):
            text = " ".join(str(a.get("value", a.get("description", a.get("type", "")))) for a in p.get("args", []))
            url, line, col = where(p.get("stackTrace"))
            level = {"warning": "warn"}.get(p.get("type", "log"), p.get("type", "log"))
            msgs.append({"level": level, "text": text, "url": url, "line": line, "column": col})

        def on_exception(p):
            d = p.get("exceptionDetails", {})
            text = (d.get("exception") or {}).get("description") or d.get("text", "Uncaught exception")
            url, line, col = where(d.get("stackTrace"))
            msgs.append({"level": "pageerror", "text": text, "url": url or d.get("url", ""), "line": line, "column": col})

        session.on("Runtime.consoleAPICalled", on_console)
        session.on("Runtime.exceptionThrown", on_exception)
        try:
            # Runtime.enable never returns while an alert/confirm/prompt is open: don't let it hang the call.
            await asyncio.wait_for(session.send("Runtime.enable"), timeout=5)
            await asyncio.sleep(0.2)  # replayed events arrive right after enable
            await asyncio.wait_for(session.send("Runtime.disable"), timeout=5)
        except asyncio.TimeoutError:
            raise RuntimeError("The page is not responding (a dialog may be open); "
                               "call browser_handle_dialog or try again.") from None
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(session.detach(), timeout=2)
        return msgs[-_BUFFER_LIMIT:]

    def console(self, index: Optional[int] = None, errors_only: bool = False, max_results: int = 50) -> str:
        async def do():
            page = await self._page()
            self._raise_if_dialog()
            return await self._console_replay(page)

        msgs = self._run(do)
        if index is not None:
            if not 0 <= index < len(msgs):
                return f"No console message at index {index} ({len(msgs)} captured)."
            m = msgs[index]
            return (f"Level:  {m['level'].upper()}\nText:   {m['text']}\nURL:    {m['url']}\n"
                    f"Line:   {m['line']}:{m['column']}")
        rows = [(i, m) for i, m in enumerate(msgs) if not errors_only or m["level"] in ("error", "pageerror")]
        if not rows:
            return "No console messages captured."
        out = []
        for i, m in rows[-max_results:]:
            text = m["text"][:160] + ("..." if len(m["text"]) > 160 else "")
            where = f" {m['url'].rsplit('/', 1)[-1]}:{m['line']}" if m["url"] else ""
            out.append(f"[{i}] {m['level'].upper()}: {text}{where}")
        return "\n".join(out)

    def network(self, index: Optional[int] = None, filter: Optional[str] = None, max_results: int = 50) -> str:
        async def do():
            return list(self._network.get(await self._page(), []))

        reqs = self._run(do)
        if index is not None:
            if not 0 <= index < len(reqs):
                return f"No request at index {index} ({len(reqs)} captured)."
            r = reqs[index]
            lines = [f"Method:   {r['method']}", f"URL:      {r['url']}", f"Type:     {r['type']}",
                     f"Status:   {r['status'] if r['status'] is not None else r['failure'] or 'pending'}"]
            if r["duration_ms"] is not None:
                lines.append(f"Duration: {r['duration_ms']}ms")
            for title, headers in (("Request headers", r["request_headers"]), ("Response headers", r["response_headers"])):
                if headers:
                    lines.append(f"{title}:")
                    lines += [f"  {k}: {v}" for k, v in headers.items()]
            return "\n".join(lines)
        rows = [(i, r) for i, r in enumerate(reqs) if not filter or filter in r["url"]]
        if not rows:
            return "No network requests captured."
        out = []
        for i, r in rows[-max_results:]:
            status = r["status"] if r["status"] is not None else (f"FAILED {r['failure']}" if r["failure"] else "pending")
            dur = f" {r['duration_ms']}ms" if r["duration_ms"] is not None else ""
            # Elide the middle: the tail (file, endpoint, query) is the informative part.
            url = r["url"] if len(r["url"]) <= 100 else f"{r['url'][:50]}...{r['url'][-47:]}"
            out.append(f"[{i}] {r['method']} {status} {r['type']} {url}{dur}")
        return "\n".join(out)
