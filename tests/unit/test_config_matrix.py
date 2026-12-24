"""What Settings accepts, refuses and derives (app/core/config.py), built
in-process with explicit values. Secrets have their own file
(test_config_secrets.py); parsing of list settings from raw environment
strings is in test_config.py, which needs a subprocess for it."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.rate_limit import parse_rate

_RATE_SETTINGS = [
    "RATE_LIMIT_DEFAULT", "RATE_LIMIT_SEARCH", "RATE_LIMIT_AUTH",
    "RATE_LIMIT_CHECKOUT", "RATE_LIMIT_CONSENT", "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS",
    "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL", "RATE_LIMIT_GUEST_CART",
]


def _settings(**values):
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize("name", _RATE_SETTINGS)
@pytest.mark.parametrize(
    "value,count,seconds",
    [
        ("300/minute", 300, 60), ("5/second", 5, 1), ("10/15 minutes", 10, 900),
        ("1/day", 1, 86400), ("2/hours", 2, 3600), ("7/3hour", 7, 10800),
    ],
)
def test_every_limit_accepts_the_documented_forms(name, value, count, seconds):
    configured = getattr(_settings(**{name: value}), name)
    assert parse_rate(configured) == (count, seconds)


@pytest.mark.parametrize("name", _RATE_SETTINGS)
@pytest.mark.parametrize(
    "value", ["0/minute", "-1/minute", "10/fortnight", "10 per minute", "10/0 minutes", "", "/minute", "10/"]
)
def test_every_limit_refuses_anything_else_at_startup(name, value):
    with pytest.raises(ValidationError):
        _settings(**{name: value})


# Not limits: the switch, and the old login setting that is only declared so
# that setting it fails startup (see its validator in app/core/config.py).
_NOT_LIMITS = {"RATE_LIMIT_ENABLED", "RATE_LIMIT_LOGIN_FAILURES"}


def test_every_limit_setting_is_covered_here():
    assert sorted(n for n in Settings.model_fields if n.startswith("RATE_LIMIT_") and n not in _NOT_LIMITS) == sorted(_RATE_SETTINGS)


@pytest.mark.parametrize(
    "name,value", [
        ("REDIS_GUEST_CART_TTL_DAYS", 0), ("CART_MAX_LINES", 0), ("BCRYPT_MAX_CONCURRENCY", 0),
        ("PASSWORD_RESET_TOKEN_EXPIRE_MINUTES", 0), ("BCRYPT_WAIT_TIMEOUT_SECONDS", 0),
    ]
)
def test_lower_bounds(name, value):
    with pytest.raises(ValidationError):
        _settings(**{name: value})
    assert getattr(_settings(**{name: value + 1}), name) == value + 1


# Stripe's zero-decimal currencies, and the three-decimal ones it charges
# in, as Stripe lists them: https://docs.stripe.com/currencies (zero-decimal)
# and https://support.stripe.com/questions/which-payments-methods-and-products-are-available-in-the-uae
# (three-decimal).
@pytest.mark.parametrize(
    "currency",
    [
        "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND",
        "VUV", "XAF", "XOF", "XPF",
        "BHD", "JOD", "KWD", "OMR", "TND",
    ],
)
def test_a_store_currency_without_two_decimals_is_refused_at_startup(currency):
    # Amounts are sent to the provider multiplied by 100 and prices are
    # stored with two decimals: in JPY a 1000 yen order would be charged
    # 100,000 yen, in KWD a tenth of its price.
    with pytest.raises(ValidationError, match="STORE_CURRENCY") as refused:
        _settings(STORE_CURRENCY=currency)
    assert "two decimal" in str(refused.value)


def test_a_store_currency_stripe_charges_in_whole_units_only_is_refused():
    # Stripe's special case (https://docs.stripe.com/currencies, "Special
    # cases"): ISK is sent with two decimals that must be 00, "You can't
    # charge fractions of ISK". Prices here have two decimals, so an order
    # of 10.50 ISK would be placed, its stock taken, and its payment then
    # refused by Stripe.
    with pytest.raises(ValidationError, match="STORE_CURRENCY") as refused:
        _settings(STORE_CURRENCY="ISK")
    assert "whole units" in str(refused.value)


# HUF and TWD are special cases only for payouts (manual payouts in
# multiples of 100), which this application does not make; their charges
# take two decimals.
@pytest.mark.parametrize("currency", ["USD", "EUR", "GBP", "HUF", "TWD"])
def test_two_decimal_store_currencies_are_accepted(currency):
    assert _settings(STORE_CURRENCY=currency).STORE_CURRENCY == currency


def test_a_password_reset_link_lives_an_hour_by_default():
    assert _settings().PASSWORD_RESET_TOKEN_EXPIRE_MINUTES == 60


def test_a_refresh_session_lasts_at_most_thirty_days_by_default():
    assert _settings().REFRESH_SESSION_MAX_DAYS == 30


def test_a_refresh_session_cannot_be_shorter_than_one_refresh_token():
    with pytest.raises(ValidationError, match="REFRESH_SESSION_MAX_DAYS"):
        _settings(REFRESH_TOKEN_EXPIRE_DAYS=7, REFRESH_SESSION_MAX_DAYS=6)
    with pytest.raises(ValidationError):
        _settings(REFRESH_TOKEN_EXPIRE_DAYS=1, REFRESH_SESSION_MAX_DAYS=0)
    assert _settings(REFRESH_TOKEN_EXPIRE_DAYS=7, REFRESH_SESSION_MAX_DAYS=7).REFRESH_SESSION_MAX_DAYS == 7
    assert _settings(REFRESH_TOKEN_EXPIRE_DAYS=1, REFRESH_SESSION_MAX_DAYS=1).REFRESH_SESSION_MAX_DAYS == 1


# DEBUG also switches uvicorn's reload on (main.py: reload=settings.DEBUG).
@pytest.mark.parametrize(
    "environment,debug,workers,pool",
    [("development", True, 1, 5), ("test", False, 4, 10)],
)
def test_debug_workers_and_pool_have_their_own_defaults_in_development(environment, debug, workers, pool):
    configured = _settings(ENVIRONMENT=environment)
    assert (configured.DEBUG, configured.WORKERS, configured.DB_POOL_SIZE) == (debug, workers, pool)
    assert configured.DB_MAX_OVERFLOW == 5
    assert configured.SQL_DEBUG is False


@pytest.mark.parametrize("environment", ["development", "test"])
def test_a_value_that_was_set_is_kept(environment):
    configured = _settings(
        ENVIRONMENT=environment, DEBUG=False, WORKERS=8, DB_POOL_SIZE="40", DB_MAX_OVERFLOW=0
    )
    assert (configured.DEBUG, configured.WORKERS) == (False, 8)
    assert (configured.DB_POOL_SIZE, configured.DB_MAX_OVERFLOW) == (40, 0)
    assert _settings(ENVIRONMENT=environment, DEBUG=True).DEBUG is True


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_deployment_ignores_debug_and_says_so(environment, caplog):
    values = {
        "ENVIRONMENT": environment, "DEBUG": True, "PAYMENT_PROVIDER": "stripe",
        "EMAIL_PROVIDER": "smtp", "FRONTEND_URL": "https://shop.example.com", "BCRYPT_ROUNDS": 12,
        "STRIPE_SECRET_KEY": "sk_test_" + "a" * 40, "STRIPE_WEBHOOK_SECRET": "whsec_" + "b" * 40,
        "POSTGRES_PASSWORD": "p" * 24, "REDIS_PASSWORD": "r" * 24, "SMTP_PASSWORD": "s" * 24,
    }

    assert _settings(**values).DEBUG is False
    assert f"DEBUG=True is ignored with ENVIRONMENT={environment}" in caplog.text


def test_database_uri_is_assembled_unless_given():
    from sqlalchemy.engine import make_url

    assembled = _settings(
        POSTGRES_USER="u",
        POSTGRES_PASSWORD="p@ss:w/rd%",
        POSTGRES_SERVER="h",
        POSTGRES_DB="d",
    )
    assert make_url(assembled.DATABASE_URI.get_secret_value()).password == "p@ss:w/rd%"
    given = _settings(DATABASE_URI="postgresql+psycopg://other@elsewhere/db")
    assert given.DATABASE_URI.get_secret_value() == "postgresql+psycopg://other@elsewhere/db"


def test_postgres_port_goes_into_the_assembled_database_uri():
    from sqlalchemy.engine import make_url

    built = _settings(POSTGRES_SERVER="h", POSTGRES_PORT="5433")

    assert make_url(built.DATABASE_URI.get_secret_value()).port == 5433


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", []),
        ("  ", []),
        ("10.0.0.1, 10.0.0.2,,", ["10.0.0.1", "10.0.0.2"]),
        ('["10.0.0.1", "fd00::/8"]', ["10.0.0.1", "fd00::/8"]),
        (["10.0.0.1"], ["10.0.0.1"]),
    ],
)
def test_trusted_proxies_forms(value, expected):
    assert _settings(TRUSTED_PROXIES=value).TRUSTED_PROXIES == expected


@pytest.mark.parametrize(
    "value", ["*", "0.0.0.0/0", "::/0", "10.0.0.5/0", "10.0.0.5,proxy.internal", "10.0.0.0/33", "['10.0.0.5']"]
)
@pytest.mark.parametrize("environment", ["development", "test"])
def test_trusted_proxies_must_name_the_proxies(environment, value):
    with pytest.raises(ValidationError):
        _settings(ENVIRONMENT=environment, TRUSTED_PROXIES=value)


@pytest.mark.parametrize(
    "name,lowest,highest",
    [
        ("ACCESS_TOKEN_EXPIRE_MINUTES", 1, 60),
        ("REFRESH_TOKEN_EXPIRE_DAYS", 1, 30),
        ("REFRESH_SESSION_MAX_DAYS", 7, 90),  # not below REFRESH_TOKEN_EXPIRE_DAYS
    ],
)
def test_token_lifetimes_are_bounded(name, lowest, highest):
    for value in (lowest, highest):
        assert getattr(_settings(**{name: value}), name) == value
    for value in (-5, 0, highest + 1, 100000):
        with pytest.raises(ValidationError, match=name):
            _settings(**{name: value})


def test_cors_origins_must_be_urls():
    assert _settings(BACKEND_CORS_ORIGINS="http://a.example,https://b.example").BACKEND_CORS_ORIGINS == [
        "http://a.example", "https://b.example",
    ]
    with pytest.raises(ValidationError):
        _settings(BACKEND_CORS_ORIGINS="not a url")
    with pytest.raises(ValidationError):
        _settings(BACKEND_CORS_ORIGINS="ftp://a.example")


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://a.example/", ["https://a.example"]),
        ("HTTPS://A.Example", ["https://a.example"]),
        ("https://a.example:443", ["https://a.example"]),
        ("http://localhost:3000/", ["http://localhost:3000"]),
        ('["http://localhost:3000/", "https://b.example:8443"]',
         ["http://localhost:3000", "https://b.example:8443"]),
        # An IPv6 host keeps exactly one pair of brackets, as in the Origin header.
        ("http://[::1]:3000/", ["http://[::1]:3000"]),
        ("https://[2001:db8::1]", ["https://[2001:db8::1]"]),
    ],
)
def test_cors_origins_are_normalized_to_the_origin_form(value, expected):
    assert _settings(BACKEND_CORS_ORIGINS=value).BACKEND_CORS_ORIGINS == expected


@pytest.mark.parametrize(
    "value",
    ["https://a.example/app", "https://a.example?x=1", "https://a.example/#f"],
)
def test_cors_origin_with_a_path_query_or_fragment_is_refused(value):
    with pytest.raises(ValidationError, match="origin"):
        _settings(BACKEND_CORS_ORIGINS=value)


@pytest.mark.parametrize(
    "value",
    ["http://user@a.example", "http://:secret@a.example"],
)
def test_cors_origin_with_a_lone_username_or_password_is_refused(value):
    # A browser's Origin header never carries userinfo; an origin that does is
    # a configuration mistake, not something to normalise by dropping it.
    with pytest.raises(ValidationError, match="origin"):
        _settings(BACKEND_CORS_ORIGINS=value)


def test_version_comes_from_the_package_not_the_environment():
    from app import __version__

    assert _settings().VERSION == __version__
    assert "VERSION" not in Settings.model_fields


# ENVIRONMENT changes security behaviour (docs published, debug, plain http),
# so it has no default: a deployment that forgets it must fail at startup, not
# run as development.
_ENVIRONMENTS = ["development", "test", "staging", "production"]


def test_environment_is_required(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT")
    with pytest.raises(ValidationError) as excinfo:
        _settings()
    assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [(("ENVIRONMENT",), "missing")]


@pytest.mark.parametrize("value", ["", "prod", "Production", "dev", "local"])
def test_environment_refuses_an_unknown_value(value):
    with pytest.raises(ValidationError) as excinfo:
        _settings(ENVIRONMENT=value)
    assert excinfo.value.errors()[0]["loc"] == ("ENVIRONMENT",)


def test_environment_accepts_exactly_the_known_values():
    assert Settings.model_fields["ENVIRONMENT"].annotation.__args__ == tuple(_ENVIRONMENTS)


@pytest.mark.parametrize("value", ["development", "test"])
def test_undeployed_environments_load_with_placeholder_secrets(value):
    assert _settings(ENVIRONMENT=value).ENVIRONMENT == value


@pytest.mark.parametrize("value", ["staging", "production"])
def test_deployed_environments_still_run_the_deployability_check(value):
    with pytest.raises(ValidationError, match="is not deployable"):
        _settings(ENVIRONMENT=value)

@pytest.mark.parametrize(
    "name, value",
    [
        ("REDIS_CART_TTL_DAYS", 0),
        ("REDIS_PRODUCT_CACHE_TTL_HOURS", 0),
        ("USER_DATA_RETENTION_DAYS", 0),
        ("GDPR_EXPORT_EXPIRY_HOURS", 0),
        ("DATA_DELETION_GRACE_PERIOD_DAYS", -1),
        ("EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS", 0),
        ("STRIPE_WEBHOOK_TOLERANCE_SECONDS", 0),
        ("SMTP_TIMEOUT_SECONDS", 0),
        ("MAX_IN_FLIGHT_REQUESTS", -1),
        ("STRIPE_EVENT_SWEEP_AFTER_MINUTES", 15),
        ("WORKERS", 0),
        ("DB_POOL_SIZE", 0),
        ("DB_MAX_OVERFLOW", -1),
        ("DB_POOL_TIMEOUT", 0),
        ("DB_POOL_RECYCLE", -2),
        ("REDIS_POOL_SIZE", 0),
        ("REDIS_POOL_TIMEOUT", 0),
    ],
)
def test_a_value_that_cannot_work_is_refused(name, value):
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})
