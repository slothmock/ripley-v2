def test_package_exposes_initial_version() -> None:
    from ripley import __version__

    assert __version__ == "0.1.0"
