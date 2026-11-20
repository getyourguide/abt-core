from abt.infra.token_usage_format import tokens_in_out_phrase


def test_tokens_in_out_phrase_labels_counts() -> None:
    assert tokens_in_out_phrase(1_234, 56) == "1,234 in · 56 out"
