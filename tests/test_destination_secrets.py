import settings

SECRETS = ("GITHUB_TOKEN", "GITHUB_APP_PRIVATE_KEY", "GITHUB_OAUTH_CLIENT_SECRET")


def stored(**extra):
    values = {"GITHUB_API_URL": "https://ghe.example.net/api/v3", "GITHUB_TOKEN": "kept"}
    values.update(extra)
    return values


def test_changed_api_address_clears_the_stored_github_secrets():
    values = stored(GITHUB_APP_PRIVATE_KEY="pem", GITHUB_OAUTH_CLIENT_SECRET="oauth")
    cleared = settings.secrets_to_clear(values, {"GITHUB_API_URL": "https://api.github.com"})
    assert sorted(cleared) == sorted(SECRETS)


def test_unchanged_address_keeps_the_secrets():
    values = stored()
    assert settings.secrets_to_clear(values, {"GITHUB_API_URL": "https://ghe.example.net/api/v3/"}) == []
    assert settings.secrets_to_clear(values, {"PUBLIC_URL": "https://x.example.net"}) == []


def test_default_address_is_not_a_change():
    assert settings.secrets_to_clear(
        {"GITHUB_TOKEN": "kept"}, {"GITHUB_API_URL": "https://api.github.com"}) == []
    assert settings.secrets_to_clear(
        {"GITHUB_API_URL": "", "GITHUB_TOKEN": "kept"}, {"GITHUB_API_URL": "https://api.github.com"}) == []


def test_a_secret_given_with_the_change_is_kept():
    values = stored(GITHUB_APP_PRIVATE_KEY="pem")
    cleared = settings.secrets_to_clear(values, {
        "GITHUB_API_URL": "https://api.github.com", "GITHUB_TOKEN": "new-token"})
    assert "GITHUB_TOKEN" not in cleared
    assert "GITHUB_APP_PRIVATE_KEY" in cleared


def test_nothing_stored_nothing_cleared():
    assert settings.secrets_to_clear({}, {"GITHUB_API_URL": "https://api.github.com"}) == []
