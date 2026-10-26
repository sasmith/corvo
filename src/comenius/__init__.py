"""Corvo's old name, kept as an alias: `comenius` is `corvo`, and `comenius.X` is `corvo.X`.

Every submodule resolves to the very same module object as its corvo twin, so old
imports, pickles and stored references (and the Lambda handlers, which the deployed
stack still names comenius.aws_lambda.*) keep working. Import corvo in new code.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys
import warnings

import corvo
from corvo import *  # noqa: F403
from corvo import __version__  # noqa: F401

warnings.warn(
    "the comenius package is now corvo; import corvo instead", DeprecationWarning, stacklevel=2
)

_OLD, _NEW = "comenius", "corvo"


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Finds comenius.X and loads it as corvo.X (the same module object)."""

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(_OLD + "."):
            return None
        real = importlib.util.find_spec(_NEW + fullname[len(_OLD) :])
        if real is None:
            return None
        is_package = real.submodule_search_locations is not None
        return importlib.util.spec_from_loader(fullname, self, is_package=is_package)

    def create_module(self, spec):
        return None  # a throwaway module; exec_module swaps in the real one

    def exec_module(self, module):
        real = importlib.import_module(_NEW + module.__name__[len(_OLD) :])
        # The import system returns sys.modules[name] after exec_module, so this makes
        # `import comenius.X` give corvo.X itself.
        sys.modules[module.__name__] = real


if not any(isinstance(f, _Alias) for f in sys.meta_path):
    sys.meta_path.insert(0, _Alias())

__path__: list[str] = []  # a package, so `import comenius.X` reaches the finder
__all__ = getattr(corvo, "__all__", [])
