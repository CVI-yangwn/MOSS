"""Facade modules that keep a split module's single namespace intact.

A large module split into a package keeps its old import path as a facade, so
callers and tests are unaffected. Rebinding a name on the facade
(``monkeypatch.setattr``, ``mock.patch``) is forwarded to each part module
that holds the name, so every function that looks it up sees the patch, as it
did when all the functions shared one module namespace. A brand-new global
(e.g. a module-level ``open`` shadowing the builtin) goes to every part.

Names a part rebinds at runtime through ``global`` are "live": the facade has
no copy of its own (it would go stale) and reads, rebinds and deletes them on
the owning part through a data descriptor.
"""

import sys
import types


class _Live:
    """Data descriptor for a ``global``-rebound name owned by one part."""

    def __init__(self, name: str, part: types.ModuleType):
        self.name = name
        self.part = part

    def __get__(self, module, owner=None):
        if module is None:
            return self
        try:
            return self.part.__dict__[self.name]
        except KeyError:
            raise AttributeError(self.name) from None

    def __set__(self, module, value):
        setattr(self.part, self.name, value)

    def __delete__(self, module):
        delattr(self.part, self.name)


class _Facade(types.ModuleType):
    _LIVE: frozenset = frozenset()

    def __setattr__(self, name, value):
        if name not in self._LIVE:
            parts = self.__dict__.get("_PARTS", ())
            holders = [part for part in parts if name in part.__dict__]
            if not holders and not name.startswith("__") and name not in self.__dict__:
                holders = list(parts)
            for part in holders:
                setattr(part, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        if name not in self._LIVE:
            parts = self.__dict__.get("_PARTS", ())
            holders = [part for part in parts if name in part.__dict__]
            for part in holders:
                delattr(part, name)
            if holders and name not in self.__dict__:
                return
        super().__delattr__(name)


def install_facade(
    module_name: str,
    parts: tuple[types.ModuleType, ...],
    live: tuple[str, ...] = (),
) -> None:
    """Re-export every name of ``parts`` from ``module_name`` and forward rebinding."""
    module = sys.modules[module_name]
    namespace = vars(module)
    for part in parts:
        for name, value in vars(part).items():
            if not name.startswith("__") and name not in live:
                namespace.setdefault(name, value)
    namespace["_PARTS"] = parts
    cls = _Facade
    if live:
        attrs = {"_LIVE": frozenset(live)}
        for name in live:
            (owner,) = [part for part in parts if name in vars(part)]
            attrs[name] = _Live(name, owner)
        cls = type("_Facade", (_Facade,), attrs)
    module.__class__ = cls
