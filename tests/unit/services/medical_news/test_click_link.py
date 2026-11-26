from app.services.medical_news import click_link


def test_click_url_joins_public_base_and_path():
    url = click_link.click_url("abcDEF123_-xyz00", "https://care.example.com/")

    assert url == f"https://care.example.com{click_link.CLICK_URL_PATH}/abcDEF123_-xyz00"


def test_click_url_is_none_without_public_base():
    """沒設 PUBLIC_BASE_URL（本機開發）時退回直連原文，而不是組出相對路徑。

    LINE 的 uri action 只收絕對網址，相對路徑會讓整張卡被 LINE 拒收。
    """
    assert click_link.click_url("abcDEF123_-xyz00", "") is None
    assert click_link.click_url("abcDEF123_-xyz00", "   ") is None


def test_new_tokens_are_unique_and_match_the_route_pattern():
    tokens = {click_link.new_click_token() for _ in range(200)}

    assert len(tokens) == 200
    assert all(click_link.is_valid_token(token) for token in tokens)


def test_is_valid_token_rejects_other_shapes():
    assert not click_link.is_valid_token("")
    assert not click_link.is_valid_token("short")
    assert not click_link.is_valid_token("a" * 17)
    assert not click_link.is_valid_token("abc/../xyz000000")
