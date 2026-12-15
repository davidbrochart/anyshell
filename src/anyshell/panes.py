"""Resizable shell panes whose sessions remain mounted during layout changes."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import count
from typing import Literal

import anyio
from anytext import events, on
from anytext.containers import Vertical
from anytext.widget import Widget
from anytext.widgets import SplitPane

from .editor import FileEditor
from .engine import Session, ShellError
from .frontend import CommandInput, RunningCursor, Shell
from .pager import Pager


@dataclass
class _Split:
    first: Shell | _Split
    second: Shell | _Split
    widget: SplitPane


class ShellWorkspace(Widget):
    """Resizable shell panes which stay mounted when their ancestry changes."""

    DEFAULT_CSS = """
    ShellWorkspace { width: 1fr; height: 1fr; }
    ShellWorkspace Shell { min-width: 0; min-height: 0; background: $surface; }
    ShellWorkspace Shell.pane-inactive { border: round $primary 30%; }
    ShellWorkspace Shell.pane-active,
    ShellWorkspace Shell.pane-active #shell-scroll,
    ShellWorkspace Shell.pane-active Transcript,
    ShellWorkspace Shell.pane-active CommandInput,
    ShellWorkspace Shell.pane-active RunningCursor,
    ShellWorkspace Shell.pane-active Pager,
    ShellWorkspace Shell.pane-active PagerLog,
    ShellWorkspace Shell.pane-active FileEditor,
    ShellWorkspace Shell.pane-active #editor-window,
    ShellWorkspace Shell.pane-active FileTextArea {
        background-tint: $foreground 4%;
    }
    ShellWorkspace.-borderless Shell,
    ShellWorkspace.-borderless Shell.pane-inactive { border: none; }
    """

    def __init__(self, session: Session, *, prompt_position="inline"):
        super().__init__(classes="-borderless")
        self.prompt_position = prompt_position
        self.show_dividers = True
        self.show_borders = False
        self.active = Shell(session, prompt_position=prompt_position)
        self.panes = [self.active]
        self._tree: Shell | _Split = self.active
        self._pane_ids = count(1)
        self._panes_by_id = {next(self._pane_ids): self.active}
        self._layout_lock = anyio.Lock()
        session.pane_host = self

    def compose(self):
        yield self.active

    def on_unmount(self) -> None:
        for pane in self._panes_by_id.values():
            if pane.session.pane_host is self:
                pane.session.pane_host = None

    def _replace(self, original, replacement):
        def replace(node):
            if node is original:
                return replacement
            if isinstance(node, _Split):
                node.first, node.second = replace(node.first), replace(node.second)
            return node

        self._tree = replace(self._tree)

    async def _settle_layout(self):
        await self.wait_for_refresh()
        await self.wait_for_refresh()

    def _sync_tree(self):
        nodes = {}

        def collect(node):
            if isinstance(node, _Split):
                nodes[node.widget] = node
                collect(node.first)
                collect(node.second)

        collect(self._tree)
        panes = []

        def read(widget):
            if isinstance(widget, Shell):
                panes.append(widget)
                return widget
            if isinstance(widget, SplitPane):
                node = nodes[widget]
                node.first, node.second = read(widget.first), read(widget.second)
                return node
            return read(widget.children[0])

        root = self._tree.widget if isinstance(self._tree, _Split) else self._tree
        self._tree = read(root)
        self.panes = panes

    @on(SplitPane.Swapped)
    def panes_swapped(self, event: SplitPane.Swapped):
        self._sync_tree()
        for pane in self.panes:
            if pane is event.pane or event.pane in pane.ancestors:
                self.active = pane
                break
        self._focus_active()

    def on_descendant_focus(self, event: events.DescendantFocus):
        if self.screen.focused is not event.widget:
            return
        for pane in self.panes:
            if event.widget is pane or pane in event.widget.ancestors:
                self.active = pane
                break
        self._mark_active()

    def on_mouse_down(self, event: events.MouseDown):
        for pane in self.panes:
            if (
                pane is not self.active or not pane.has_focus_within
            ) and pane.region.contains(event.screen_x, event.screen_y):
                self.active = pane
                self._focus_active()
                break

    def _mark_active(self):
        for pane in self.panes:
            pane.set_class(len(self.panes) > 1 and pane is self.active, "pane-active")
            pane.set_class(
                len(self.panes) > 1 and pane is not self.active, "pane-inactive"
            )

    def _focus_active(self):
        pane = self.active
        if pane.query(FileEditor):
            target = pane.query_one(FileEditor).query_one("#file-text")
        elif pane.query(Pager):
            target = pane.query_one(Pager)
        elif pane._active_view is not None and pane._active_view.can_focus:
            target = pane._active_view
        elif pane._git_diff is not None and not pane._git_diff.terminal_visible:
            target = pane._git_diff.query_one("#git-diff-file")
        elif pane._busy and pane.prompt_position == "inline":
            target = pane.query_one(RunningCursor)
        else:
            target = pane.query_one(CommandInput)
        self.screen.set_focus(target, scroll_visible=False)
        self._mark_active()

    def list_panes(self) -> list[dict[str, int | str | bool]]:
        return [
            {"id": pane_id, "cwd": pane.session.cwd, "focused": pane is self.active}
            for pane_id, pane in self._panes_by_id.items()
            if pane.is_attached
        ]

    def _pane_by_id(self, pane_id: int) -> Shell:
        pane = self._panes_by_id.get(pane_id)
        if pane is None or not pane.is_attached:
            raise ShellError(f"no such pane: {pane_id}")
        return pane

    def pane_session(self, pane_id: int) -> Session:
        return self._pane_by_id(pane_id).session

    def focus_pane_id(self, pane_id: int) -> None:
        self.active = self._pane_by_id(pane_id)
        self._focus_active()

    async def split_session(
        self,
        session: Session,
        orientation: Literal["horizontal", "vertical"],
        *,
        before: bool = False,
    ) -> int:
        async with self._layout_lock:
            original = next(
                (pane for pane in self.panes if pane.session is session), None
            )
            if original is None or not original.is_attached:
                raise ShellError("the source pane is closed")
            with anyio.CancelScope(shield=True):
                return await self._split_pane(original, orientation, before=before)

    async def split_active(self, orientation: Literal["horizontal", "vertical"]):
        await self.split_session(self.active.session, orientation)

    async def _split_pane(self, original, orientation, *, before) -> int:
        self._sync_tree()
        session = Session(
            original.session.filesystem, allow_external=original.session.allow_external
        )
        session.cwd = original.session.cwd
        session.commands = original.session.commands.copy()
        session.chat_factory = original.session.chat_factory
        session.pane_host = self
        new = Shell(session, prompt_position=self.prompt_position, focus_on_mount=False)
        first, second = Vertical(), Vertical()
        split = SplitPane(
            first,
            second,
            orientation=orientation,
            min_first=4,
            min_second=4,
            show_divider=self.show_dividers,
        )
        split.divider.tooltip = (
            "Drag or Alt+right-drag to resize; Alt+left-drag swaps panes; "
            "arrows adjust; Enter resets; Alt+D toggles lines"
        )
        # Mounting yields to the UI before the original shell is reparented.
        # Paint only once both live panes are inside the completed split.
        with self.app.batch_update():
            await original.parent.mount(split, before=original)
            original.reparent(second if before else first)
            first_shell, second_shell = (new, original) if before else (original, new)
            self._replace(original, _Split(first_shell, second_shell, split))
            self.panes.insert(self.panes.index(original) + (0 if before else 1), new)
            await (first if before else second).mount(new)
        pane_id = next(self._pane_ids)
        self._panes_by_id[pane_id] = new
        await self._settle_layout()
        self.active = new
        self._focus_active()
        return pane_id

    def focus_pane(self, direction: Literal["up", "down", "left", "right"]):
        source = self.active.region
        horizontal = direction in {"left", "right"}
        candidates = []
        for pane in self.panes:
            if pane is self.active or not pane.region.width or not pane.region.height:
                continue
            target = pane.region
            gap = {
                "left": source.x - target.right,
                "right": target.x - source.right,
                "up": source.y - target.bottom,
                "down": target.y - source.bottom,
            }[direction]
            if gap < 0:
                continue
            start, end = (
                (source.y, source.bottom) if horizontal else (source.x, source.right)
            )
            other_start, other_end = (
                (target.y, target.bottom) if horizontal else (target.x, target.right)
            )
            overlap = min(end, other_end) - max(start, other_start)
            distance = abs((start + end) - (other_start + other_end))
            candidates.append(((overlap <= 0, gap, max(0, -overlap), distance), pane))
        if candidates:
            self.active = min(candidates, key=lambda candidate: candidate[0])[1]
            self._focus_active()

    def toggle_dividers(self):
        self.show_dividers = not self.show_dividers
        for split in self.query(SplitPane):
            split.show_divider = self.show_dividers

    def toggle_borders(self):
        """Toggle borders for existing panes and panes mounted later."""
        self.show_borders = not self.show_borders
        self.set_class(not self.show_borders, "-borderless")

    async def close_active(self):
        await self.close_pane(self.active)

    async def close_pane(self, closing: Shell):
        async with self._layout_lock:
            if closing in self.panes:
                with anyio.CancelScope(shield=True):
                    await self._close_pane(closing)

    async def _close_pane(self, closing: Shell):
        self._sync_tree()
        if len(self.panes) == 1:
            return
        index = self.panes.index(closing)
        previous_active = self.active

        def find_parent(node):
            if isinstance(node, _Split):
                if node.first is closing or node.second is closing:
                    return node
                return find_parent(node.first) or find_parent(node.second)
            return None

        parent = find_parent(self._tree)
        sibling = parent.second if parent.first is closing else parent.first
        survivor = sibling.widget if isinstance(sibling, _Split) else sibling
        # Promotion and removal must not paint as two stacked siblings.
        with self.app.batch_update():
            survivor.reparent(parent.widget.parent, before=parent.widget)
            self._replace(parent, sibling)
            self.panes.remove(closing)
            pane_id = next(
                key for key, pane in self._panes_by_id.items() if pane is closing
            )
            del self._panes_by_id[pane_id]
            closing.session.pane_host = None
            remaining = (
                self.panes[min(index, len(self.panes) - 1)]
                if previous_active is closing
                else previous_active
            )
            await parent.widget.remove()
            self.active = remaining
            self._mark_active()
        await self._settle_layout()
        self.active = remaining
        self._focus_active()
