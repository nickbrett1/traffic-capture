"""Smoke test: the src-layout package installs and imports cleanly."""


def test_package_imports():
    import traffic_capture

    assert traffic_capture.__version__
