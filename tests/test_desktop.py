from budget import desktop


def test_self_test_starts_server_and_serves_home():
    assert desktop.self_test() == 0
