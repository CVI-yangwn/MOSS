import pytest

from moss.providers import EBILL, ModelProtocol


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://ebill.baidu-int.com", "http://ebill.baidu-int.com/v1"),
        ("http://ebill.baidu-int.com/", "http://ebill.baidu-int.com/v1"),
        ("http://ebill.baidu-int.com/v1", "http://ebill.baidu-int.com/v1"),
        ("http://ebill.baidu-int.com/v1/", "http://ebill.baidu-int.com/v1"),
        ("https://proxy.example/prefix", "https://proxy.example/prefix/v1"),
        ("https://proxy.example/prefix/V1/", "https://proxy.example/prefix/V1"),
        ("", "/v1"),
    ],
)
def test_openai_api_root_is_canonical(value, expected):
    assert EBILL.openai_api_root(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://ebill.baidu-int.com/v1", "http://ebill.baidu-int.com"),
        ("http://ebill.baidu-int.com/v1/", "http://ebill.baidu-int.com"),
        ("https://proxy.example/prefix/v1", "https://proxy.example/prefix"),
        ("https://proxy.example/prefix", "https://proxy.example/prefix"),
        ("", ""),
    ],
)
def test_anthropic_api_root_avoids_double_v1(value, expected):
    assert EBILL.anthropic_api_root(value) == expected


def test_protocol_endpoints_are_constructed_once():
    assert EBILL.models_url("http://ebill.baidu-int.com") == "http://ebill.baidu-int.com/v1/models"
    assert EBILL.api_url(
        "http://ebill.baidu-int.com/v1",
        ModelProtocol.OPENAI_RESPONSES,
        "responses",
    ) == "http://ebill.baidu-int.com/v1/responses"
    assert EBILL.api_url(
        "http://ebill.baidu-int.com/v1",
        ModelProtocol.ANTHROPIC_MESSAGES,
        "v1/messages",
    ) == "http://ebill.baidu-int.com/v1/messages"


def test_query_and_fragment_survive_normalization():
    assert EBILL.openai_api_root("https://proxy.example/root?tenant=a#x") == (
        "https://proxy.example/root/v1?tenant=a#x"
    )


def test_ebill_identity_uses_exact_hostname_or_explicit_provider():
    assert EBILL.is_endpoint("https://ebill.baidu-int.com/v1")
    assert EBILL.is_endpoint("https://custom.example/v1", "ebill")
    assert EBILL.has_trusted_host("https://ebill.baidu-int.com/v1")
    assert not EBILL.has_trusted_host("https://custom.example/v1")
    assert not EBILL.is_endpoint("https://ebill.baidu-int.com.evil.example/v1")
    assert not EBILL.is_endpoint("https://custom.example/v1")


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ("ebill", "ebill-ebill"),
        ("My Pool", "ebill-my-pool"),
        ("a.b+c", "ebill-a-b-c"),
        ("", "ebill-default"),
    ],
)
def test_pi_profile_provider_ids_remain_legacy_compatible(profile, expected):
    assert EBILL.provider_id_for_harness("pi", profile_name=profile) == expected


def test_codex_reserved_provider_ids_are_rendered_safely():
    assert EBILL.provider_id_for_harness(
        "codex", configured_id="openai", base_url="http://ebill.baidu-int.com/v1"
    ) == "ebill"
    assert EBILL.provider_id_for_harness(
        "codex", configured_id="openai", base_url="https://proxy.example/v1"
    ) == "openai-custom"
    assert EBILL.provider_id_for_harness(
        "codex", configured_id="my-provider", base_url="https://proxy.example/v1"
    ) == "my-provider"
    assert EBILL.provider_id_for_harness(
        "codex", configured_id="bad.provider]\n[evil", base_url="https://proxy.example/v1"
    ) == "bad-provider-evil"


def test_protocol_names_map_to_each_harness_vocabulary():
    assert EBILL.catalog_endpoint_type(ModelProtocol.ANTHROPIC_MESSAGES) == "anthropic"
    assert EBILL.catalog_endpoint_type(ModelProtocol.OPENAI_RESPONSES) == "openai"
    assert EBILL.codex_wire_api(ModelProtocol.OPENAI_RESPONSES) == "responses"
    assert EBILL.pi_api_name(ModelProtocol.OPENAI_CHAT) == "openai-completions"
    assert EBILL.grok_backend_name(ModelProtocol.OPENAI_CHAT) == "chat_completions"
    with pytest.raises(ValueError):
        EBILL.codex_wire_api(ModelProtocol.OPENAI_CHAT)


def test_claude_request_alias_only_strips_terminal_kiro():
    assert EBILL.request_model_id("claude", "claude-sonnet-5-5-kiro") == "claude-sonnet-5-5"
    assert EBILL.request_model_id("claude", "kiro-claude") == "kiro-claude"
    assert EBILL.request_model_id("codex", "claude-sonnet-5-5-kiro") == "claude-sonnet-5-5-kiro"
