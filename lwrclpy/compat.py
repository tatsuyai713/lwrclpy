from types import ModuleType
import inspect

from .message_utils import _assign


class _ScalarField:
    """Keep the generated getter/setter callable alongside numeric or text access."""

    def __new__(cls, value, owner, accessor):
        obj = super().__new__(cls, value)
        obj._owner = owner
        obj._accessor = accessor
        return obj

    def __call__(self, *args):
        return self._accessor(self._owner, *args)

    def __reduce__(self):
        return self._base, (self._base(self),)


class _IntegerField(_ScalarField, int):
    _base = int


class _FloatField(_ScalarField, float):
    _base = float


class _StringField(_ScalarField, str):
    _base = str


_SCALAR_FIELDS = {int: _IntegerField, float: _FloatField, str: _StringField}


def _scalar_field(value, owner, accessor):
    return _SCALAR_FIELDS[type(value)](value, owner, accessor)


def _time_property(accessor):
    def read(instance):
        return _IntegerField(accessor(instance), instance, accessor)

    return property(read, accessor)


def _is_swig_sequence_instance(value) -> bool:
    type_name = type(value).__name__.lower()
    if "vector" in type_name or "array" in type_name:
        return hasattr(value, "__iter__")
    return (
        hasattr(value, "this")
        and hasattr(value, "__iter__")
        and (hasattr(value, "size") or hasattr(value, "__len__"))
        and (hasattr(value, "begin") or hasattr(value, "end") or hasattr(value, "front") or hasattr(value, "back"))
    )


def _patch_message_class(cls):
    if getattr(cls, "__lwrclpy_attr_patched__", False):
        return
    cls_name = getattr(cls, "__name__", "")
    if cls_name.endswith("PubSubType") or "vector" in cls_name.lower() or "array" in cls_name.lower():
        return
    try:
        inst = cls()
    except Exception:
        return
    if _is_swig_sequence_instance(inst):
        return

    simple_fields = []
    scalar_only = True
    for name in dir(inst):
        if name.startswith("_"):
            continue
        try:
            attr = getattr(inst, name)
        except Exception:
            continue
        if not callable(attr):
            continue
        try:
            sig = inspect.signature(attr)
            params = list(sig.parameters.values())
            if any(p.default is inspect._empty and p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params[1:]):
                continue
        except Exception:
            pass
        try:
            value = attr()
            if type(value) not in (int, float, bool, str):
                scalar_only = False
        except TypeError:
            continue
        except Exception:
            continue
        simple_fields.append(name)

    if not simple_fields:
        return

    # Pre-warm message_utils field name caches so that clone_message /
    # expose_callable_fields never need to call dir() for this class.
    try:
        from .message_utils import _callable_fields_cache, _field_names_cache, _SKIP_FIELDS
        _callable_fields_cache[cls] = tuple(simple_fields)
        if cls not in _field_names_cache:
            all_fields = tuple(
                n for n in dir(inst)
                if not n.startswith("_") and n not in _SKIP_FIELDS
            )
            _field_names_cache[cls] = all_fields
        # Only omit buffer endpoints if every public field was identified.
        if scalar_only and tuple(simple_fields) == _field_names_cache[cls]:
            cls.__lwrclpy_scalar_only__ = True
    except Exception:
        pass

    simple_fields = frozenset(simple_fields)
    time_fields = {}
    if cls_name in ("Time", "Duration") and cls.__module__.startswith("builtin_interfaces.msg"):
        for field in ("sec", "nanosec"):
            if field in simple_fields and callable(getattr(cls, field, None)):
                time_fields[field] = getattr(cls, field)
                setattr(cls, field, _time_property(time_fields[field]))
    parameter_arrays = set()
    if cls_name == "ParameterValue" and cls.__module__.startswith("rcl_interfaces."):
        from .parameters import ParameterType, _VALUE_FIELDS, _parameter_array_accessor
        for type_ in (ParameterType.BYTE_ARRAY, ParameterType.INTEGER_ARRAY, ParameterType.DOUBLE_ARRAY):
            field = _VALUE_FIELDS[type_]
            if field in simple_fields:
                parameter_arrays.add(field)
                setattr(cls, field, _parameter_array_accessor(getattr(cls, field), type_))
        cls.__lwrclpy_parameter_arrays__ = parameter_arrays

    def __getattr__(self, name):
        if name in simple_fields:
            try:
                attr = object.__getattribute__(self, name)
                if callable(attr):
                    return attr()
            except Exception:
                pass
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in time_fields:
            # Reading the property first would allocate a scalar wrapper
            # around a value that is about to be replaced.
            time_fields[name](self, value)
            return
        if name in parameter_arrays:
            # Invalid typed data must not fall through to a Python attribute
            # shadowing different contents in the native ParameterValue.
            getattr(cls, name)(self, value)
            return
        if name in simple_fields:
            try:
                attr = object.__getattribute__(self, name)
                if callable(attr):
                    attr(value)
                    return
            except Exception:
                pass
        object.__setattr__(self, name, value)

    # Preserve existing __getattr__/__setattr__ if present by chaining
    if "__getattr__" not in cls.__dict__:
        cls.__getattr__ = __getattr__
    if "__setattr__" not in cls.__dict__:
        cls.__setattr__ = __setattr__
    setattr(cls, "__lwrclpy_attr_patched__", True)


def patch_message_class(cls):
    _patch_message_class(cls)


def _patch_module(mod: ModuleType):
    for name in dir(mod):
        try:
            obj = getattr(mod, name)
        except Exception:
            continue
        if isinstance(obj, type):
            _patch_message_class(obj)
            patch_kwargs = globals().get("_patch_kwargs_init")
            if (callable(patch_kwargs) and not obj.__name__.endswith("PubSubType")
                    and not (hasattr(obj, "thisown") and hasattr(obj, "__iter__"))):
                patch_kwargs(obj)


def _patch_service_module(module):
    # Service wrappers expose Request/Response classes with SWIG setters.
    for cls in tuple(vars(module).values()):
        if (isinstance(cls, type) and cls.__name__.endswith(("_Request", "_Response"))
                and hasattr(cls, "thisown")):
            _patch_kwargs_init(cls, service=True)


def patch_known_message_modules():
    patch_loaded_msg_modules()
    install_message_import_hook()


def patch_loaded_msg_modules():
    import sys

    for name, module in list(sys.modules.items()):
        if not module:
            continue
        if name.endswith(".msg") or ".msg." in name:
            _patch_module(module)
        elif name.endswith(".srv") or ".srv." in name:
            _patch_service_module(module)


def install_message_import_hook():
    import builtins
    import sys

    if getattr(builtins, "__lwrclpy_msg_import_hook__", False):
        return

    original_import = builtins.__import__

    def _lwrclpy_import(name, globals=None, locals=None, fromlist=(), level=0):
        module = original_import(name, globals, locals, fromlist, level)
        try:
            if fromlist and name.endswith((".msg", ".srv")):
                # Re-importing an already patched class should not walk the
                # entire package. A new or replaced class still triggers a scan.
                namespace = vars(module)
                if all(getattr(namespace.get(key), "__lwrclpy_kwargs_patched__", False)
                       for key in fromlist):
                    return module
            package = name.partition(".")[0]
            # Skip unrelated imports without allocating a set of every name
            # in fromlist. Generated classes can also be imported by submodule.
            for suffix, patch in ((".msg", _patch_module), (".srv", _patch_service_module)):
                root = package + suffix
                if name == package or name == root or name.startswith(root + "."):
                    loaded = sys.modules.get(root)
                    if loaded is not None:
                        patch(loaded)
                    if name.startswith(root + ".") and name in sys.modules:
                        patch(sys.modules[name])
        except Exception:
            pass
        return module

    builtins.__import__ = _lwrclpy_import
    builtins.__lwrclpy_msg_import_hook__ = True


def ensure_common_interface_constants():
    """Apply constant compatibility for currently loaded message modules.

    Constants are intentionally not hard-coded here. Message modules are patched
    based on the classes that are actually imported and available at runtime.
    """
    patch_loaded_msg_modules()


def _patch_kwargs_init(cls, *, service=False):
    """Allow msg classes to accept kwargs and assign via setters/attributes."""
    if getattr(cls, "__lwrclpy_kwargs_patched__", False):
        return
    _orig_init = getattr(cls, "__init__", None)
    if not callable(_orig_init):
        return

    direct_fields = getattr(cls, "__lwrclpy_parameter_arrays__", ())
    if cls.__name__ in ("Time", "Duration") and cls.__module__.startswith("builtin_interfaces.msg"):
        direct_fields = ("sec", "nanosec")

    def _patched_init(self, *args, **kwargs):
        if service:
            _orig_init(self, *args)
            for name, value in kwargs.items():
                setter = getattr(cls, name, None)
                if name.startswith("_") or not callable(setter):
                    raise TypeError(f"Unknown field {cls.__name__}.{name}")
                setter(self, value)
                # Preserve the attribute convention used by unpatched srv classes.
                setattr(self, name, value)
            return
        try:
            _orig_init(self, *args)
        except Exception:
            try:
                _orig_init(self)
            except Exception:
                pass
        if not kwargs:
            return
        for k, v in kwargs.items():
            if k in direct_fields:
                setattr(self, k, v)
                continue
            try:
                if not _assign(self, k, v):
                    setattr(self, k, v)
            except Exception:
                continue

    try:
        cls.__init__ = _patched_init
        cls.__lwrclpy_kwargs_patched__ = True
    except Exception:
        pass


def patch_kwargs_for_common_interfaces():
    """Patch loaded message classes to accept kwargs and future imports too."""
    patch_loaded_msg_modules()
    install_message_import_hook()
