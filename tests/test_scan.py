from scripts.scan import findings


def test_private_data_without_disclosing_the_match() -> None:
    data = "\n".join(
        [
            ".".join(map(str, [203, 0, 113, 1])),
            "person@" + "example.invalid",
            "sk-" + "a" * 32,
        ]
    )
    assert list(findings(data)) == [(1, "IPv4"), (2, "email"), (3, "key")]
    assert not list(findings("sha256:" + "b" * 64))
