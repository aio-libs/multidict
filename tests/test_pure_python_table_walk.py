"""A finalizer that runs while the pure-Python implementation walks a key's
hash chain can resize the table or remove entries under the walk."""

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import multidict._multidict_py as _pure

OPS: dict[str, Callable[[_pure.MultiDict[str]], object]] = {
    "getall": lambda md: md.getall("key", []),
    "delitem": lambda md: md.__delitem__("key"),
    "popone": lambda md: md.popone("key", None),
    "popall": lambda md: md.popall("key", None),
    "setitem": lambda md: md.__setitem__("key", "new"),
}


def _finalizing_md(nth: int, resize: bool) -> tuple[_pure.MultiDict[str], list[bool]]:
    """A multidict that, just before a walk hands out its nth entry, does
    what a finalizer could: grow past a resize if `resize`, then drop the key.
    Clear the returned flag to stop it."""
    armed = [True]
    seen = 0

    def maybe_finalize(md: _pure.MultiDict[str]) -> None:
        nonlocal seen
        seen += 1
        if armed[0] and seen == nth:
            if resize:
                for i in range(64):
                    md.add(f"pad{i}", "pad")
            md.popall("key", None)

    class Keys(_pure._HtKeys[str]):
        def iter_hash(self, hash_: int) -> Iterator[Any]:
            for item in super().iter_hash(hash_):
                maybe_finalize(md)
                yield item

    class Hooked(_pure.MultiDict[str]):
        def _walk(self, hash_: int) -> Iterator[Any]:
            for item in super()._walk(hash_):
                maybe_finalize(self)
                yield item

    md = Hooked([("key", "v1"), ("other", "o"), ("key", "v2"), ("key", "v3")])
    md._keys.__class__ = Keys
    return md, armed


def _assert_consistent(md: _pure.MultiDict[Any]) -> None:
    keys = md._keys
    live = [e for e in keys.entries if e is not None]
    assert len(live) == md._used == len(list(md.items()))
    for idx in keys.indices:
        assert idx < 0 or keys.entries[idx] is not None
    for e in live:
        assert any(e2 is e for _, _, e2 in keys.iter_hash(e.hash))


@pytest.mark.parametrize("resize", [False, True], ids=["delete", "resize"])
@pytest.mark.parametrize("nth", [1, 2])
@pytest.mark.parametrize("op", OPS)
def test_finalizer_mid_walk(op: str, nth: int, resize: bool) -> None:
    md, armed = _finalizing_md(nth, resize)

    with contextlib.suppress(KeyError):  # delitem() finding the key gone
        OPS[op](md)
    armed[0] = False

    _assert_consistent(md)
    # popone() is done before the walk reaches a second entry
    expected = {"setitem": ["new"], "popone": ["v2", "v3"] if nth == 2 else []}
    assert md.getall("key", []) == expected.get(op, [])


@pytest.mark.parametrize("op", ["delitem", "popone", "popall"])
def test_unique_key_removed_after_a_resize_mid_walk(op: str) -> None:
    class Hooked(_pure.MultiDict[str]):
        def _walk(self, hash_: int) -> Iterator[Any]:
            walk = super()._walk(hash_)
            item = next(walk)
            for i in range(64):
                self.add(f"pad{i}", "pad")
            yield item
            yield from walk

    md = Hooked([("key", "v"), ("other", "o")])
    assert not md._keys.maybe_dups

    OPS[op](md)

    _assert_consistent(md)
    assert "key" not in md
    assert len(md) == 65


FINALIZERS: dict[str, Callable[[_pure.MultiDict[int]], object]] = {
    "add": lambda md: md.add("added", -1),
    "popall": lambda md: md.popall("k0"),
    "clear": lambda md: md.clear(),
}


def _fill(md: _pure.MultiDict[int]) -> None:
    while md._keys.usable:
        md.add("full", 0)


@pytest.mark.parametrize("finalizer", FINALIZERS)
@pytest.mark.parametrize(
    ("prepare", "grow"),
    [
        (lambda md: None, lambda md: md.extend([("a", 1), ("b", 2)])),
        (_fill, lambda md: md.add("z", 9)),
    ],
    ids=["reserve", "add"],
)
def test_finalizer_while_a_resize_builds_the_new_table(
    prepare: Callable[[_pure.MultiDict[int]], object],
    grow: Callable[[_pure.MultiDict[int]], object],
    finalizer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [(f"k{i}", i) for i in range(4)]
    md: _pure.MultiDict[int] = _pure.MultiDict(items)
    prepare(md)
    # the same steps, with the finalizer's done before the resize
    expected: _pure.MultiDict[int] = _pure.MultiDict(md)
    FINALIZERS[finalizer](expected)
    grow(expected)

    new = _pure._HtKeys.new
    fired = False

    def finalizing_new(log2_size: int, entries: list[Any]) -> Any:
        nonlocal fired
        if not fired:
            fired = True
            FINALIZERS[finalizer](md)
        return new(log2_size, entries)

    monkeypatch.setattr(_pure._HtKeys, "new", finalizing_new)
    grow(md)

    assert fired
    _assert_consistent(md)
    assert list(md.items()) == list(expected.items())
