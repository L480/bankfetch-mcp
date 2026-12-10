import pytest

from bankfetch import checklist
from bankfetch.checklist import State, step, visible

ITEMS = [(f"k{i}", f"Bank {i}") for i in range(10)] + [("amex", "American Express (DE)")]


def run(state, keys, height=5):
    outcome = None
    for key in keys:
        state, outcome = step(state, key, ITEMS, height)
    return state, outcome


def test_move_clamps():
    s, _ = run(State(frozenset()), ["up", "down", "down", "j", "k"])
    assert s.cursor == 2
    s, _ = run(State(frozenset()), ["down"] * 50)
    assert s.cursor == len(ITEMS) - 1


def test_toggle_and_all():
    s, _ = run(State(frozenset()), ["space", "down", "space", "space"])
    assert s.selected == {"k0"}
    s, _ = run(s, ["a"])
    assert s.selected == {k for k, _ in ITEMS}
    s, _ = run(s, ["a"])
    assert s.selected == frozenset()


def test_scroll_keeps_cursor_visible():
    s, _ = run(State(frozenset()), ["down"] * 7, height=3)
    assert s.cursor == 7 and s.top == 5
    s, _ = run(s, ["up"] * 7, height=3)
    assert s.top == 0


def test_filter_and_hidden_selection_kept():
    s, _ = run(State(frozenset({"k0"})), ["/", "a", "m", "e", "x"])
    assert s.filtering and visible(ITEMS, s.query) == [ITEMS[-1]]
    s, _ = run(s, ["enter", "space"])
    assert not s.filtering and s.selected == {"k0", "amex"}
    s, _ = run(s, ["a"])
    assert s.selected == {"k0"}
    s, _ = run(s, ["/", "backspace", "backspace", "backspace", "backspace"])
    assert s.query == "" and s.cursor == 0


def test_filter_hotkeys_are_text_and_esc_leaves():
    s, _ = run(State(frozenset()), ["/", "q", "a", "esc"])
    assert s.query == "qa" and not s.filtering
    assert visible(ITEMS, "") == ITEMS


def test_confirm_and_abort():
    assert run(State(frozenset()), ["enter"])[1] == "confirm"
    assert run(State(frozenset()), ["q"])[1] == "abort"
    assert run(State(frozenset()), ["esc"])[1] == "abort"
    assert run(State(frozenset()), ["/", "ctrl-c"])[1] == "abort"


def test_space_with_no_match_is_noop():
    s, _ = run(State(frozenset()), ["/", "z", "z", "enter", "space"])
    assert s.selected == frozenset()


def test_render_lines():
    s, _ = run(State(frozenset({"amex"})), ["down"])
    lines = checklist.render(s, ITEMS, "Banks", 3, 80)
    assert len(lines) == 3 + 3
    assert "[ ] Bank 1" in lines[2] and lines[2].startswith(">")
    assert "1 selected" in lines[-1]


def feed(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))


def test_plain_numbers_names_and_empty(monkeypatch, capsys):
    items = [("amex", "American Express"), ("c24", "C24")]
    feed(monkeypatch, ["", "2", "AMEX, c24", "1 c24"])
    assert checklist.choose(items, {"amex"}, "t") == {"amex"}
    assert checklist.choose(items, {"amex"}, "t") == {"c24"}
    assert checklist.choose(items, set(), "t") == {"amex", "c24"}
    assert checklist.choose(items, set(), "t") == {"amex", "c24"}
    assert "[x] American Express" in capsys.readouterr().err


def test_plain_dash_and_invalid_then_valid(monkeypatch, capsys):
    items = [("amex", "American Express"), ("c24", "C24")]
    feed(monkeypatch, ["-", "9", "nope", "c24"])
    assert checklist.choose(items, {"amex"}, "t") == set()
    assert checklist.choose(items, set(), "t") == {"c24"}
    assert "Unknown bank: 9" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["0", "x"])
def test_parse_rejects(raw):
    assert checklist._parse(raw, [("a", "A")]) is None
