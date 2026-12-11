"""Compatibility entry point for the permit usage-briefing feature.

The implementation lives in :mod:`service.domain.permits`; this module re-exports
its public surface so callers may import either name.
"""
from .permits import (  # noqa: F401
    ACTIONS,
    PROTECTED_DOMAIN,
    REPLAY_ACTIONS,
    LANGUAGE_NAMES,
    combo_display,
    combo_key,
    compile_baseline,
    compile_expression,
    configure,
    coverage,
    enumerate_distributions,
    expression_cap,
    inspect_briefing,
    inspect_shift,
    ingest_batch,
    ingest_receipt,
    issue_briefing,
    list_briefings,
    list_disputes,
    normalize_item,
    normalize_items,
    normalize_receipt,
    normalize_languages,
    open_shift,
    plan_application,
    protection_check,
    reconcile_briefings,
    reconcile_printed_set,
    resolve_dispute,
    render_paper_line,
    solve_assignment,
    tighten_item_interval,
    verify_individual_tightness,
)

__all__ = [
    "ACTIONS", "PROTECTED_DOMAIN", "REPLAY_ACTIONS", "LANGUAGE_NAMES",
    "combo_display", "combo_key", "compile_baseline", "compile_expression",
    "configure", "coverage", "enumerate_distributions", "expression_cap",
    "inspect_briefing", "inspect_shift", "ingest_batch", "ingest_receipt",
    "issue_briefing", "list_briefings", "list_disputes", "normalize_item",
    "normalize_items", "normalize_receipt", "normalize_languages", "open_shift",
    "plan_application", "protection_check", "reconcile_briefings",
    "reconcile_printed_set", "resolve_dispute", "render_paper_line",
    "solve_assignment", "tighten_item_interval", "verify_individual_tightness",
]
