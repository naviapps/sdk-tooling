"""Read an SDK's native build declaration and select its Rust C ABI products."""

from .ffi import FfiProduct
from .manifest import FFI_OPTIONS, product_options
from .manifest import sdk_relative_path as sdk_relative_path
from .manifest import select_product as select_product


def ffi_product(root=None, kind=None, *, factory=FfiProduct):
    root, products = product_options(root)
    options = select_product(products, kind)
    return factory(root, **{key: value for key, value in options.items() if key in FFI_OPTIONS})
