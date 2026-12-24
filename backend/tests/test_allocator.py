import platform

from allocator import keep_heap_compact


def test_applies_wherever_glibc_is_used():
    assert keep_heap_compact() is (platform.libc_ver()[0] == "glibc")
