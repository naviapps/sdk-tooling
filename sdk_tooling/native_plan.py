"""Read an SDK's native build declaration and select its Rust C ABI products."""

from .ffi import FfiProduct
from .manifest import FFI_OPTIONS, product_options
from .manifest import sdk_relative_path as sdk_relative_path


def select_product(products, kind):
    if kind is not None:
        if kind not in products:
            raise ValueError("Unknown native artifact: " + kind)
        return products[kind]
    if len(products) != 1:
        raise ValueError("Select one of the native artifacts: " + ", ".join(products))
    return next(iter(products.values()))


def ffi_product(root=None, kind=None, *, factory=FfiProduct):
    root, products = product_options(root)
    options = select_product(products, kind)
    return factory(root, **{key: value for key, value in options.items() if key in FFI_OPTIONS})
