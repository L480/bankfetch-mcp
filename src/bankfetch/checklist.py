import os
import re
import select
import shutil
import sys
from dataclasses import dataclass, replace

Item = tuple[str, str]

HINT = "↑/↓ move · space toggle · a all · / filter · enter confirm"


@dataclass(frozen=True)
class State:
    selected: frozenset[str]
    cursor: int = 0
    top: int = 0
    query: str = ""
    filtering: bool = False


def visible(items: list[Item], query: str) -> list[Item]:
    q = query.lower()
    return [it for it in items if q in it[0].lower() or q in it[1].lower()]


def _scroll(cursor: int, top: int, rows: int, height: int) -> int:
    if cursor < top:
        top = cursor
    elif cursor >= top + height:
        top = cursor - height + 1
    return max(0, min(top, max(0, rows - height)))


def step(state: State, key: str, items: list[Item], height: int) -> tuple[State, str | None]:
    rows = visible(items, state.query)
    height = max(1, height)
    if key == "ctrl-c" or (key in ("q", "esc") and not state.filtering):
        return state, "abort"
    if key == "up":
        cursor = max(0, state.cursor - 1)
    elif key == "down":
        cursor = min(max(0, len(rows) - 1), state.cursor + 1)
    elif state.filtering:
        cursor = state.cursor
        if key in ("enter", "esc"):
            state = replace(state, filtering=False)
        elif key == "backspace":
            state = replace(state, query=state.query[:-1])
        elif len(key) == 1:
            state = replace(state, query=state.query + key)
        rows = visible(items, state.query)
    elif key == "enter":
        return state, "confirm"
    elif key in ("k", "j"):
        cursor = max(0, state.cursor - 1) if key == "k" else min(len(rows) - 1, state.cursor + 1)
    elif key == "/":
        cursor = state.cursor
        state = replace(state, filtering=True)
    elif key == "space" and rows:
        cursor = state.cursor
        name = rows[cursor][0]
        state = replace(state, selected=state.selected ^ {name})
    elif key == "a":
        cursor = state.cursor
        keys = frozenset(k for k, _ in rows)
        if keys <= state.selected:
            state = replace(state, selected=state.selected - keys)
        else:
            state = replace(state, selected=state.selected | keys)
    else:
        cursor = state.cursor
    cursor = max(0, min(cursor, len(rows) - 1))
    return replace(state, cursor=cursor, top=_scroll(cursor, state.top, len(rows), height)), None


def render(state: State, items: list[Item], title: str, height: int, cols: int) -> list[str]:
    rows = visible(items, state.query)
    lines = [f"\x1b[1m{title}\x1b[0m"]
    for i in range(state.top, min(len(rows), state.top + height)):
        key, label = rows[i]
        mark = "x" if key in state.selected else " "
        arrow = ">" if i == state.cursor else " "
        lines.append(f"{arrow} [{mark}] {label}  \x1b[2m{key}\x1b[0m")
    if not rows:
        lines.append("  (no match)")
    lines.append(HINT)
    shown = (
        f"/{state.query}" + ("_" if state.filtering else "")
        if state.query or state.filtering
        else ""
    )
    lines.append(f"{len(state.selected)} selected  {shown}".rstrip())
    return [_clip(line, cols) for line in lines]


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _clip(line: str, cols: int) -> str:
    if len(_ANSI.sub("", line)) < cols:
        return line
    return _ANSI.sub("", line)[: cols - 1]


_ESCAPES = {
    "\x1b[A": "up",
    "\x1b[B": "down",
    "\x1bOA": "up",
    "\x1bOB": "down",
}


def _read_key(fd: int) -> str:
    data = os.read(fd, 1)
    if not data:
        return "ctrl-c"
    if data == b"\x1b":
        seq = b"\x1b"
        while select.select([fd], [], [], 0.05)[0] and len(seq) < 3:
            seq += os.read(fd, 1)
        return _ESCAPES.get(seq.decode("latin-1"), "esc")
    if data == b"\x03":
        return "ctrl-c"
    if data in (b"\r", b"\n"):
        return "enter"
    if data in (b"\x7f", b"\x08"):
        return "backspace"
    if data == b" ":
        return "space"
    while True:
        try:
            return data.decode()
        except UnicodeDecodeError:
            data += os.read(fd, 1)


def _interactive() -> bool:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    try:
        import termios  # noqa: F401
    except ImportError:
        return False
    return True


def _run_tty(items: list[Item], selected: set[str], title: str) -> set[str]:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    state = State(frozenset(selected))
    drawn = 0
    out = sys.stderr

    def draw() -> None:
        nonlocal drawn
        size = shutil.get_terminal_size()
        height = max(1, size.lines - 4)
        lines = render(state, items, title, height, size.columns)
        if drawn:
            out.write(f"\r\x1b[{drawn - 1}A" if drawn > 1 else "\r")
        out.write("\x1b[J" + "\r\n".join(lines))
        out.flush()
        drawn = len(lines)

    def height() -> int:
        return max(1, shutil.get_terminal_size().lines - 4)

    try:
        tty.setcbreak(fd)
        out.write("\x1b[?25l")
        draw()
        while True:
            state, outcome = step(state, _read_key(fd), items, height())
            if outcome == "abort":
                raise KeyboardInterrupt
            if outcome == "confirm":
                return set(state.selected)
            draw()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        if drawn:
            out.write(f"\r\x1b[{drawn - 1}A" if drawn > 1 else "\r")
        out.write("\x1b[J\x1b[?25h")
        out.flush()


def _parse(raw: str, items: list[Item]) -> set[str] | None:
    keys = {k.lower(): k for k, _ in items}
    picked: set[str] = set()
    for tok in re.split(r"[,\s]+", raw.strip()):
        if tok.isdigit() and 1 <= int(tok) <= len(items):
            picked.add(items[int(tok) - 1][0])
        elif tok.lower() in keys:
            picked.add(keys[tok.lower()])
        else:
            print(f"Unknown bank: {tok}", file=sys.stderr)
            return None
    return picked


def _run_plain(items: list[Item], selected: set[str], title: str) -> set[str]:
    print(title, file=sys.stderr)
    for i, (key, label) in enumerate(items, 1):
        print(f"  {i:>2}. [{'x' if key in selected else ' '}] {label}  {key}", file=sys.stderr)
    while True:
        raw = input(
            "Banks (numbers or names, comma-separated; Enter keeps the marked ones): "
        ).strip()
        if not raw:
            return set(selected)
        if raw == "-":
            return set()
        picked = _parse(raw, items)
        if picked is not None:
            return picked


def choose(items: list[Item], selected: set[str], title: str) -> set[str]:
    if _interactive():
        return _run_tty(items, selected, title)
    return _run_plain(items, selected, title)
