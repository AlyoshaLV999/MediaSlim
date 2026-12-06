from mediaslim.dedupe.scanner import build_safe_groups


def test_non_transitive_chain_is_not_merged():
    # A~B and B~C, but A is not verified same as C.
    adjacency = {
        0: {1},
        1: {0, 2},
        2: {1},
    }
    groups = build_safe_groups(adjacency, [300, 200, 100])
    assert groups == [[0, 1]]
