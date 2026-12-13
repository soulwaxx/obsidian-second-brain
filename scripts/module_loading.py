"""Load package-owned Python files with supported importlib APIs."""
import importlib.util
import sys


def load_source(name, path):
    """Register before execution; preserve legacy alias/re-execution behavior."""
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    module = sys.modules.get(name)
    previous = module.__dict__.copy() if module is not None else None
    if module is None:
        module = importlib.util.module_from_spec(spec)
    else:
        module.__name__ = spec.name
        module.__loader__ = spec.loader
        module.__package__ = spec.parent
        module.__spec__ = spec
        module.__file__ = spec.origin
        module.__cached__ = spec.cached
        if spec.submodule_search_locations is not None:
            module.__path__ = spec.submodule_search_locations
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            # Successful re-execution keeps the module identity. If it raises,
            # restore the previous bindings and registration, not partial globals.
            module.__dict__.clear()
            module.__dict__.update(previous)
            sys.modules[name] = module
        raise
    return sys.modules[name]
