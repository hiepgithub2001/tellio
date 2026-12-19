"""Keep the historical src/*.py commands and Python imports working."""

import importlib
import runpy
import sys


def legacy(name, module):
    if name == "__main__":
        runpy.run_module(module, run_name="__main__")
    else:
        sys.modules[name] = importlib.import_module(module)
