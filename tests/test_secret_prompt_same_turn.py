"""Parent regression: a saved credential must work in the requesting turn."""


def test_save_refreshes_the_requesting_turn_scope(tmp_path, monkeypatch):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from agent.secret_scope import (
        set_secret_scope, reset_secret_scope, set_multiplex_context,
        reset_multiplex_context, get_secret,
    )
    from api.secret_prompt import _persist_secret_value
    home = tmp_path / 'profile'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_CONFIG_PATH', str(home / 'config.yaml'))
    name = 'WEBUI_SAME_TURN_TEST_VALUE'
    value = 'synthetic-never-real-credential'
    monkeypatch.delenv(name, raising=False)
    mapping = {'EXISTING_SYNTHETIC_VALUE': 'preserve-me'}
    ht = set_hermes_home_override(str(home))
    st = set_secret_scope(mapping, profile_home=str(home))
    mt = set_multiplex_context(True)
    try:
        result = _persist_secret_value(name, value, str(home))
        assert result.get('success') is True
        assert get_secret(name) == value, 'Saved value is stranded in a discarded temporary scope'
        assert get_secret('EXISTING_SYNTHETIC_VALUE') == 'preserve-me'
    finally:
        reset_multiplex_context(mt)
        reset_secret_scope(st)
        reset_hermes_home_override(ht)


def test_saver_status_cannot_echo_a_value_in_allowed_fields(tmp_path, monkeypatch):
    import hermes_cli.config as config
    from api.secret_prompt import _persist_secret_value
    value = 'synthetic-result-canary'
    monkeypatch.setattr(config, 'save_env_value_secure', lambda *a: {
        'success': True, 'stored_as': value, 'validated': value,
    })
    result = _persist_secret_value('FIXTURE_NAME', value, str(tmp_path))
    assert result == {'success': True, 'stored_as': 'FIXTURE_NAME', 'validated': False}


def test_missing_profile_home_refuses_before_saver(tmp_path, monkeypatch):
    import pytest
    import hermes_cli.config as config
    from api.secret_prompt import _persist_secret_value, SecretSafetyUnsupported
    calls = []
    monkeypatch.setattr(config, 'save_env_value_secure', lambda *a: calls.append(a))
    with pytest.raises(SecretSafetyUnsupported):
        _persist_secret_value('FIXTURE_NAME', 'synthetic-only', '')
    assert not calls
