# Changelog

## Unreleased

## 0.9.0 — 2026-12-15

- Chat with Tau using `?`, choose a provider with `tau --provider`, and ask
  Tau to list, split, or focus shell panes and run commands in them.
- Ask Tau about selected lines in interactive Git diffs and toggle a terminal
  alongside the diff. Inline edit diffs keep their text visible during resizing.
- Render submitted Tau prompts as Markdown and highlight shell and Python
  commands. Expand multiline inline drafts into the shell scrollback.
- Add `git checkout`, `git merge`, `git rebase` for linear history, and
  `git pull`. Add `rg` for file searches and `history` for command history.
- Require AnyText 9.6.1 for the diff resizing fixes and AnyTau 0.6.0 for
  the optional `tau` extra on Python 3.12 and later.

## 0.8.0 — 2026-12-04

- Add `git restore` for restoring working files and `git restore --staged`
  for unstaging changes. Show status hints and color staged entries green.
- Support recursive searches with `grep -r` or `grep --recursive`.
- Decode ANSI colors before wrapping transcript output to keep terminal
  redraws aligned.

## 0.7.0 — 2026-12-02

- Run host executables by name or prefix a command with `!` to choose the
  host executable explicitly. External commands support pipelines,
  redirection, and cancellation.
- Add optional embedded terminals on Linux and macOS. Interactive programs
  share the shell transcript and scrollbar, and full-screen programs can
  take over the pane.
- Add an interactive Git diff viewer with side-by-side and unified layouts,
  file selection, search, line wrapping, and change markers. Require Anytext
  9.5.0 for the released diff widget.
- Add Git push, fetch, and remote management, and keep remote transfers
  responsive in native sessions.
- Support more `ls` flags, clear the screen with Ctrl+L, and restore keyboard
  focus when clicking an unfocused pane.

## 0.6.0 — 2026-11-22

- Host command-provided interactive widgets in the current pane with
  `ctx.open_view()`, restoring the prompt and releasing services on close.

- Preserve Cyclopts help colors at the terminal while keeping help plain in
  pipelines, assignments and file redirections, including nested command help.

- Accept Cyclopts apps as commands, with nested subcommands, async callbacks,
  captured help and version output, and subcommand/option completion.

- Expose `stdout.is_terminal` so commands choose their own terminal presentation
  while pipes, assignments and redirections retain raw output. Move ls's column
  and table rendering into the command and support command-provided Rich layouts.

- Discover external command registration hooks through the `anyshell.commands`
  entry-point group at startup. Use `--disable NAME` to exclude plugins or the
  repeatable `--plugin NAME` option to select specific plugins.

- Close the current pane with Ctrl+D at an empty prompt, quitting the app when
  it is the last pane. With nonempty input, Ctrl+D deletes the next character.

## 0.5.0 — 2026-11-18

- Add cooperative job suspension with `kill -STOP` / `kill -CONT`, `fg`, `bg`,
  and Ctrl+Z. Preserve suspended pipelines and scripts, and pause `sleep`'s
  remaining duration. Custom commands can use `ctx.checkpoint()` and `ctx.sleep()`.

- Add session-local Python variables, `for`/`while` loops, and `if` statements
  around shell commands, with `{...}` argument expressions and structured output
  capture through assignments. Reserve command names against Python bindings,
  keep loops cancellable, and indent multiline blocks in the prompt.

## 0.4.0 — 2026-11-16

- Require Anytext 9.2.1 for desktop and browser UI, with joined split dividers
  and transparent divider backgrounds that stay unchanged during interaction.

- Keep pane promotion and removal in one visual update when closing a split,
  avoiding a temporary jump of the surviving pane.

- Hide terminal borders by default; Alt+O restores them when desired.

- Give the active pane a subtle, theme-aware background tint, including its
  prompt, output, pager, and editor, so borderless panes remain distinguishable.

- Toggle terminal borders with Alt+O, including inactive and newly created panes.

- Paint pane splits only after both shells are mounted in the finished layout,
  preventing a brief top/bottom split during Alt+V.

## 0.3.0 — 2026-11-15

- Require the published Anytext 9.2 release for desktop and browser UI features,
  replacing the default editable sibling checkout.

- Add `tail` with `-n`, file and pipeline input, and cancellable `tail -f`
  following on local and in-memory filesystems, including truncation handling.

- Add async `fs.open()` read handles with independent cursors and latched change
  notifications. `tail -f` waits for Anyshell filesystem mutations without
  polling, OS watchers, or extra threads.

- Resize splits by dragging shell borders and shared corners, or with
  Alt+right-drag over pane content. Swap live panes with Alt+left-drag,
  preserving session state and keyboard navigation after swaps.

- Toggle split divider lines with Alt+D while retaining invisible drag handles.

- Focus neighboring panes spatially with Alt+Up/Down/Left/Right, and use
  Ctrl+Up/Down for whole-command history in the multiline editor.

- Add `exit [STATUS]` to close the issuing pane, quit the last pane, or end a
  headless session, cancelling its background jobs and skipping later commands.

- Use Anytext's `Widget.reparent()` for live shell panes, removing placeholder
  widgets and manual pane positioning. Allow browser builds to bundle a local
  Anytext checkout with `--anytext-source`.

- Add nested side-by-side and stacked shell panes with Anytext `SplitPane`,
  draggable dividers, pane navigation and closing, and independent sessions over
  a shared filesystem. Preserve live commands and drafts across layout changes.

- Add a Ctrl+R history-search popup with live substring matching, arrow navigation,
  accepting a command for editing, and cancellation that restores the draft.

- Support `>`, `>>`, and `<` file redirections in commands, pipelines, and
  background jobs on local and in-memory filesystems.

- Add `ln -s` / `ln --symbolic` with relative, absolute workspace, directory, and
  dangling symbolic links in both local and in-memory filesystems.

- Display `find` results as one path per line, preserving structured pipeline
  records and keeping `ls` output in columns.

## 0.2.1 — 2026-11-14

- Append a space after completed command names, ready for arguments.

- Preserve the current job list in background commands so `jobs &` lists
  existing running tasks.

- Skip pending editor repaints during teardown to avoid accessing cleared styles.

- Keep a space between the bottom prompt and cursor.

- List only running background tasks in `jobs`, keeping automatic launch and
  completion notifications.

- Keep the foreground cursor's normal themed color instead of the read-only
  warning color, in both prompt layouts and light and dark themes.

- Keep the bottom prompt row visible and read-only during foreground commands,
  preventing flicker and transcript resizing while preserving cursor blinking.

- Reject directories explicitly during local text I/O so Windows reports
  `is a directory` consistently, while preserving genuine permission errors.

- Format common filesystem errors centrally for all commands, using workspace
  paths and consistent messages instead of host paths and OS errno text.

- Use consistent missing-file and directory errors in `more` and `less` across
  desktop and browser filesystems, without exposing host filesystem paths.

## 0.2.0 — 2026-11-14

- Cancel pending prompt auto-scroll when scrolling up, and preserve manual
  scrollback during later layout or output updates.

- Acquire pager keyboard focus synchronously before reporting readiness, so its
  first navigation key is not lost during the view transition.

- Synchronize prompt cursor positioning and pager readiness with rendered layout,
  and wait for focus restoration in foreground-command tests.

- Open and check all pager files before showing `more` or `less`, reporting
  missing or unreadable files directly without flashing the pager.

- Keep the transcript width during pager teardown so missing-file errors do not
  wrap one character per line.

- Keep the active cursor focused when clicking terminal background, borders,
  prompt labels, or output.

- Highlight selection backgrounds while preserving original text colors and formatting.

- Support mouse selection, highlighting, and copying in the transcript and pager,
  including clipboard writes in the browser demo.

- Remove completed jobs after `jobs` reports them, without reusing job IDs.

- Anchor overflowing inline transcripts at the bottom when restoring the prompt,
  including late layout updates after large listings.

- Restore the terminal cursor to the prompt after long output scrolls the screen.

- Advance to a fresh prompt line when Enter submits empty or whitespace-only input.

- Support sequential commands separated by `;`, including trailing semicolons.

- Keep the foreground waiting cursor blinking while input remains read-only.

- Make `sleep` silent and show a blank cursor line while foreground commands run.

- Hide the prompt during foreground commands and restore it on completion or
  cancellation, keeping foreground and background execution visually distinct.

- Run background commands and pipelines with `&`; track, await, and cancel them
  with `jobs`, `wait`, and `kill` on desktop and in the browser.

- Support `rm -r` directory trees and `rm -f` missing paths, including `rm -rf`.

- Highlight regex search matches in `less`.

- Remove the filename header from `more` and `less`.

- Render transcript and pager text at their available width instead of letting
  Rich measurement wrap wide output at the process console width.

- Format command help at the current output width instead of a fixed 88 columns,
  including `-h`, `--help`, and `help COMMAND`.

- Disable xterm scrollback so the browser terminal does not reserve an unused
  scrollbar gutter; Anyshell retains its own scrollback.

- Use canvas rendering for continuous browser terminal borders and block glyphs
  at different display scales.

- Fit the browser terminal inside its padding and border so the footer remains
  fully visible, including in compact viewports.

- Process file-editor shortcuts in input order so saving includes preceding edits
  and closing the editor does not fall through to the application quit binding.
- Wait for rendered pager content in browser regression tests.
- Advertise pager readiness after rendering, wait for deferred focus and scroll
  updates in UI tests, and retain browser failure screenshots in CI.

## 0.1.0 — 2026-11-09

Initial release of Anyshell, a portable Python command shell for desktop and browser use.

- Independent async engine with bounded Python object pipelines, cooperative
  cancellation, and support for asyncio and Trio through AnyIO.
- Local and in-memory workspace filesystems with portable POSIX-style paths.
- Typed Python commands and options parsed with Cyclopts; help and errors are
  displayed inside the shell.
- File operations including `ls`, `cd`, `pwd`, `mkdir`, `rmdir`, `touch`, `write`,
  `rm`, `mv`, `cp`, recursive `cp -r`, and `find`.
- Streaming commands including `echo`, `cat`, `grep`, `where`, `select`, `sort`,
  and `count`.
- Optional Anytext frontend with inline or bottom prompts, scrollback, history,
  and cursor-adjacent completion menus for commands, paths, and options.
- Multiline input with quote, pipe, and backslash continuations and ordered
  execution of newline-separated commands.
- In-shell text editing with save shortcuts, dirty indicators, and confirmation
  before discarding edits.
- `more` and `less` pagers for files and pipeline output, with forward/backward
  regex search in `less`.
- Thread-free Pyodide browser demo and regression coverage for both prompt layouts.
- Native tests on asyncio and Trio, cross-platform CI, package builds, and
  tag-triggered publishing to PyPI through a trusted publisher.
