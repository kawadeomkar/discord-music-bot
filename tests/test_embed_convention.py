"""Golden rule 4 over src/, pinned: every user-visible reply is an embed.

MusicContext.send leads a response with the Now Playing block, so a message's
`content` string renders as loose text above it. Passing one type-checks and lints
clean, so this walk is the only thing that notices."""

import ast
from pathlib import Path

import src

# The calls that put a message in a channel or change one already there.
_SENDS = frozenset(
    {"send", "reply", "edit", "send_with_np", "send_message", "edit_message"}
)

# The choke points every reply goes through forward their own `content` parameter
# to discord.py. The walk holds each of their callers to passing none.
_FORWARDERS = frozenset(
    {
        "src/main.py:MusicContext.send",
        "src/musicplayer.py:MusicPlayer.send_with_np",
    }
)


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _content(call: ast.Call) -> list[ast.expr]:
    """What the call passes as message content: positionals and `content=`."""
    passed = [arg for arg in call.args if not _is_none(arg)]
    passed += [
        kw.value
        for kw in call.keywords
        if kw.arg == "content" and not _is_none(kw.value)
    ]
    return passed


class _Walk(ast.NodeVisitor):
    def __init__(self, where: str) -> None:
        self.where = where
        self.scope: list[str] = []
        self.sends = 0
        self.forwarded: set[str] = set()
        self.found: list[str] = []

    def _enter(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _enter
    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SENDS:
            self.sends += 1
            here = f"{self.where}:{'.'.join(self.scope)}"
            for passed in _content(node):
                if here in _FORWARDERS and isinstance(passed, ast.Name):
                    if passed.id == "content":
                        self.forwarded.add(here)
                        continue
                self.found.append(f"{self.where}:{node.lineno} {ast.unparse(node)}")
        self.generic_visit(node)


def _walk_src() -> list[_Walk]:
    root = Path(src.__file__).parent
    walks = []
    for path in sorted(root.rglob("*.py")):
        walk = _Walk(f"src/{path.relative_to(root)}")
        walk.visit(ast.parse(path.read_text()))
        walks.append(walk)
    return walks


def test_no_send_carries_a_content_string() -> None:
    found = [line for walk in _walk_src() for line in walk.found]
    assert not found, (
        "a send passes message content, which renders as loose text above the Now "
        "Playing block (golden rule 4: use notice_embed / send_embed):\n  "
        + "\n  ".join(found)
    )


def test_every_forwarder_still_forwards() -> None:
    """An entry whose function moved or stopped forwarding would excuse nothing,
    and a new choke point would need to be listed."""
    forwarded = set().union(*(walk.forwarded for walk in _walk_src()))
    assert forwarded == _FORWARDERS


def test_the_walk_finds_the_sends() -> None:
    """A walk that matched nothing would pass the check above."""
    assert sum(walk.sends for walk in _walk_src()) >= 80


def test_a_content_string_is_found() -> None:
    walk = _Walk("src/x.py")
    walk.visit(
        ast.parse(
            "async def f(ctx, m):\n"
            "    await ctx.send('hi')\n"
            "    await m.edit(content=f'{m}')\n"
            "    await ctx.send(None, embed=e)\n"
        )
    )
    assert [line.split(" ")[0] for line in walk.found] == ["src/x.py:2", "src/x.py:3"]
