import vad2mqtt


def test_version_is_exported():
    assert isinstance(vad2mqtt.__version__, str)
    assert vad2mqtt.__version__
