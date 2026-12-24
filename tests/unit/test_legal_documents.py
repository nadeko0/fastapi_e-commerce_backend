from datetime import UTC, datetime

import pytest

from app.api.v1.cart import guest_cart_cookie_name
from app.api.v1.legal import get_cookie_policy, get_privacy_policy, get_terms_of_service
from app.core.config import settings
from app.services.legal_documents import load_legal_document


@pytest.mark.parametrize(
    "name, version, effective",
    [
        ("privacy-policy", "1.3", datetime(2026, 12, 24, tzinfo=UTC)),
        ("terms-of-service", "1.1", datetime(2026, 11, 28, tzinfo=UTC)),
        ("cookie-policy", "1.1", datetime(2026, 11, 28, tzinfo=UTC)),
    ],
)
def test_builtin_documents_load_with_expected_version_and_date(name, version, effective):
    doc = load_legal_document(name)

    assert doc.version == version
    assert doc.effective_date == effective
    assert "{last_updated}" in doc.text


def test_unknown_placeholder_raises_value_error_naming_it(tmp_path, monkeypatch):
    (tmp_path / "privacy-policy.md").write_text(
        '---\nversion: "2.0"\neffective: 2026-12-01\n---\n\nHello {unexpected_token}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "LEGAL_DOCS_DIR", str(tmp_path))

    with pytest.raises(ValueError, match="unexpected_token"):
        get_privacy_policy()


def test_legal_docs_dir_overrides_builtin_text_and_caches_per_dir_and_name(tmp_path, monkeypatch):
    override = tmp_path / "terms-of-service.md"
    override.write_text(
        '---\nversion: "2.3"\neffective: 2026-12-15\n---\n\nCustom terms for {company_name} on {last_updated}.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "LEGAL_DOCS_DIR", str(tmp_path))

    rendered = get_terms_of_service()
    assert rendered.version == "2.3"
    assert rendered.last_updated == datetime(2026, 12, 15, tzinfo=UTC)
    assert rendered.content == f"Custom terms for {settings.PROJECT_NAME} on 2026-12-15."

    # Cached per (dir, name): changing the file in place keeps the cached version until dir changes.
    override.write_text(
        '---\nversion: "9.9"\neffective: 2027-01-01\n---\n\nChanged on disk\n',
        encoding="utf-8",
    )
    assert get_terms_of_service().version == "2.3"

    # Switching back to built-in resolves a different (dir, name) key.
    monkeypatch.setattr(settings, "LEGAL_DOCS_DIR", None)
    assert get_terms_of_service().version == "1.1"


def test_rendered_terms_and_privacy_reflect_legal_corrections():
    terms = get_terms_of_service()
    lowered_terms = terms.content.lower()

    assert "online dispute resolution" not in lowered_terms
    assert "odr" not in lowered_terms
    assert "alternative dispute resolution" in lowered_terms
    assert "14 days of being informed" in terms.content
    assert "at least 16 years old" in terms.content
    assert "gdpr requirement" not in lowered_terms

    privacy = get_privacy_policy()
    assert "Stripe" in privacy.content
    assert "Article 18" in privacy.content
    assert "GDPR Chapter V" in privacy.content


def test_rendered_privacy_policy_shows_the_configured_deletion_grace_period(monkeypatch):
    monkeypatch.setattr(settings, "DATA_DELETION_GRACE_PERIOD_DAYS", 3)

    privacy = get_privacy_policy()

    assert "grace period of 3 day(s)" in privacy.content
    assert "about 10 years" not in privacy.content
    assert "the tax and accounting law that applies to the store requires" in privacy.content


def _operator_document(tmp_path, monkeypatch, raw: str, name: str = "terms") -> str:
    """Write `raw` as `name`.md in an operator's LEGAL_DOCS_DIR, byte for byte."""
    (tmp_path / f"{name}.md").write_bytes(raw.encode("utf-8"))
    monkeypatch.setattr(settings, "LEGAL_DOCS_DIR", str(tmp_path))
    return name


def test_a_document_without_an_opening_front_matter_marker_is_refused(tmp_path, monkeypatch):
    # No opening "---": the first line is front matter, and the "---" further
    # down must not be taken as the closing one.
    name = _operator_document(
        tmp_path, monkeypatch,
        'title\nversion: "1.0"\neffective: 2026-12-01\n---\nBody\n',
    )

    with pytest.raises(ValueError, match="missing front matter"):
        load_legal_document(name)


def test_unterminated_front_matter_is_refused(tmp_path, monkeypatch):
    name = _operator_document(
        tmp_path, monkeypatch, '---\nversion: "1.0"\neffective: 2026-12-01\n\nBody\n'
    )

    with pytest.raises(ValueError, match="unterminated front matter"):
        load_legal_document(name)


def test_blank_and_comment_lines_in_front_matter_are_skipped(tmp_path, monkeypatch):
    name = _operator_document(
        tmp_path, monkeypatch,
        "---\n"
        "\n"
        "# the text the operator agreed to\n"
        'version: "3.0"\n'
        "effective: 2026-12-01\n"
        "---\n"
        "\nBody\n",
    )

    doc = load_legal_document(name)

    assert doc.version == "3.0"
    assert doc.effective_date == datetime(2026, 12, 1, tzinfo=UTC)


def test_a_front_matter_value_may_contain_a_colon(tmp_path, monkeypatch):
    name = _operator_document(
        tmp_path, monkeypatch,
        '---\nversion: "1.0:beta"\neffective: 2026-12-01\n---\n\nBody\n',
    )

    assert load_legal_document(name).version == "1.0:beta"


def test_a_document_without_a_version_is_refused(tmp_path, monkeypatch):
    # The version is written into consent records (GDPR Art. 7(1)): a
    # document without one must not be served under an invented version.
    name = _operator_document(
        tmp_path, monkeypatch, "---\neffective: 2026-12-01\n---\n\nBody\n"
    )

    with pytest.raises(ValueError, match="missing 'version'"):
        load_legal_document(name)


def test_a_document_without_an_effective_date_is_refused(tmp_path, monkeypatch):
    name = _operator_document(tmp_path, monkeypatch, '---\nversion: "1.0"\n---\n\nBody\n')

    with pytest.raises(ValueError, match="missing 'effective'"):
        load_legal_document(name)


@pytest.mark.parametrize("version_line", ['version: ""', "version:"])
def test_a_document_with_an_empty_version_is_refused(tmp_path, monkeypatch, version_line):
    name = _operator_document(
        tmp_path, monkeypatch,
        f"---\n{version_line}\neffective: 2026-12-01\n---\n\nBody\n",
    )

    with pytest.raises(ValueError, match="missing 'version'"):
        load_legal_document(name)


def test_a_single_quoted_value_is_unquoted(tmp_path, monkeypatch):
    name = _operator_document(
        tmp_path, monkeypatch,
        "---\nversion: '2.5'\neffective: 2026-12-01\n---\n\nBody\n",
    )

    assert load_legal_document(name).version == "2.5"


def test_empty_front_matter_is_reported_as_missing_the_version(tmp_path, monkeypatch):
    # `---` immediately followed by the closing `---`: empty front matter, not
    # unterminated front matter.
    name = _operator_document(tmp_path, monkeypatch, "---\n---\n\nBody\n")

    with pytest.raises(ValueError, match="missing 'version'"):
        load_legal_document(name)


def test_the_body_may_start_on_the_line_after_the_closing_marker(tmp_path, monkeypatch):
    name = _operator_document(
        tmp_path, monkeypatch,
        '---\nversion: "1.0"\neffective: 2026-12-01\n---\nFirst paragraph\nSecond paragraph\n',
    )

    assert load_legal_document(name).text == "First paragraph\nSecond paragraph"


def test_rendered_cookie_policy_names_only_guest_cart_cookie():
    policy = get_cookie_policy()
    lowered = policy.content.lower()

    assert guest_cart_cookie_name() in policy.content
    assert str(settings.REDIS_GUEST_CART_TTL_DAYS) in policy.content
    assert "csrf" not in lowered
    assert "session" not in lowered
