"""Cout LLM : meme libelle partout, jamais de tarif par defaut silencieux. Donnees fictives."""

from analyzers.llm_enricher import COST_UNKNOWN_LABEL, TokenUsage
from generators.business_doc_generator import _generate_footer
from generators.global_audit_generator import GlobalAuditGenerator
import rosetta_analyze

KNOWN = "claude-sonnet-4-6"
UNKNOWN = "modele-interne-sans-tarif"


def _usage():
    return TokenUsage(input_tokens=100_000, output_tokens=20_000)


def test_cost_label_known_vs_unknown():
    assert _usage().cost_label(KNOWN) == "$0.6000"
    assert _usage().cost_label(UNKNOWN) == COST_UNKNOWN_LABEL


def test_merge_adds_every_counter():
    total = TokenUsage(input_tokens=1, output_tokens=2, enriched_flags=3)
    total.merge(TokenUsage(input_tokens=10, output_tokens=20, cache_read_tokens=5, retried_flags=1))
    assert (total.input_tokens, total.output_tokens, total.cache_read_tokens) == (11, 22, 5)
    assert (total.enriched_flags, total.retried_flags) == (3, 1)


def test_console_summary_does_not_price_unknown_model(capsys):
    rosetta_analyze._print_usage_summary(_usage(), UNKNOWN)
    out = capsys.readouterr().out
    assert COST_UNKNOWN_LABEL in out and "$" not in out


def test_footer_has_no_default_tariff_for_unknown_model():
    footer = _generate_footer(_usage(), UNKNOWN)
    assert COST_UNKNOWN_LABEL in footer
    assert "$3.00" not in footer and "$15.00" not in footer


def test_global_cost_section_marks_unknown_cost():
    lines = GlobalAuditGenerator()._section_cost_report(_usage(), UNKNOWN)
    assert any(COST_UNKNOWN_LABEL in line for line in lines)


def test_meta_cost_uses_effective_model():
    assert rosetta_analyze._meta_cost(_usage(), UNKNOWN, 0.0) == COST_UNKNOWN_LABEL
    assert rosetta_analyze._meta_cost(None, UNKNOWN, 0.0) == "$0.00"
    assert rosetta_analyze._meta_cost(_usage(), KNOWN, 0.6) == "$0.6000"


def test_footer_model_line_comes_from_model_line():
    from generators.model_info import model_line

    for model in (KNOWN, UNKNOWN):
        assert model_line(model, False) in _generate_footer(_usage(), model)
