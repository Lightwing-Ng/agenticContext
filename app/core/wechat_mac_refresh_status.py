"""Validate bounded, presentation-only WeChat refresh progress.

Code version: v1.7.1-codex.0
"""

from __future__ import annotations


PHASES = frozenset(
    {"queued", "preparing", "members", "reading", "archive", "comparing", "checking",
     "saving", "verifying", "complete"}
)
COUNTERS = (
    "parts_total",
    "parts_completed",
    "part_current",
    "part_rows_total",
    "part_rows_processed",
    "checked",
    "reused_rows",
    "reused_scopes",
    "reused_scope_sources",
    "skipped_scope_sources",
    "repair_dependent_scopes",
    "candidates",
    "skipped_parts",
    "unavailable_parts",
    "excluded",
    "upgraded",
    "reparsed",
    "conflicts",
    "known_conflicts",
)
PROGRESS_FIELDS = frozenset({
    "phase", "partial", "member_snapshot", "excluded_reasons",
    "scope_issue_reasons", "scope_recheck_reasons", *COUNTERS,
})
SCOPE_ISSUES = frozenset({
    "scope_native_table_unavailable", "scope_native_row_budget_exceeded",
    "scope_archive_timeline_unverified", "scope_projection_failed", "scope_account_binding_unavailable",
})
RECHECK_REASONS = frozenset({
    "new_or_changed_source", "scope_not_previously_complete", "no_valid_previous_receipt",
    "archive_or_projection_policy_changed", "ambiguous_or_changed_conversation", "source_not_fully_verified",
})
MAX_COUNTER = 2**53 - 1
ROW_EXCLUSION_REASONS = frozenset({
    "row_app_system_type_conflict",
    "row_compressed_text_backend_unavailable",
    "row_missing_authenticated_sender",
    "row_missing_zstd_dictionary",
    "row_pat_scope_conflict",
    "row_projection_rejected",
    "row_unsupported_server_identifier",
    "row_unsupported_storage_class",
    "row_unsupported_typed_projection",
    "row_wcdb_decode_failure",
})

FAILED_MESSAGE = "Chat history could not be refreshed safely. Try again shortly."
ACCOUNT_TIMEOUT_MESSAGE = (
    "WeChat account refresh reached its time limit. Reload the conversation list "
    "to check for updates before trying again."
)
STORAGE_FAILURE_MESSAGE = (
    "Not enough free disk space to refresh this chat. Free up space and try again."
)
_PUBLICATION_FAILURES = {
    "Another process is publishing the Mac recovery bank.":
        "Another archive update is publishing. Try again after it finishes.",
    "Canonical inputs changed before reuse or publication.":
        "The saved archive changed before publication. Reload the conversation and try again.",
    "A reused baseline requires private owned parent directories.":
        "The staged archive could not be verified in its private directory.",
    "Open-file inspection is required before baseline reuse.":
        "The local service could not check for open files before saving the archive.",
    "Baseline open-file inspection did not complete.":
        "The local service could not check for open files before saving the archive.",
    "The baseline has an open handle or cannot be inspected safely.":
        "The staged archive is still open or its file handles could not be verified. Try again shortly.",
    "The verified candidate changed before reuse or publication.":
        "The staged archive changed before publication. Try again shortly.",
    "The candidate or canonical inputs changed during storage rebinding.":
        "The staged archive changed before publication. Try again shortly.",
}
SAFE_FAILURE_MESSAGES = frozenset(
    {FAILED_MESSAGE, ACCOUNT_TIMEOUT_MESSAGE, STORAGE_FAILURE_MESSAGE, *_PUBLICATION_FAILURES.values()}
)


def publication_failure_message(error):
    """Return fixed copy for recognized refusals, never the exception text."""
    if type(error) is not ValueError or len(error.args) != 1 or type(error.args[0]) is not str:
        return FAILED_MESSAGE
    return _PUBLICATION_FAILURES.get(error.args[0], FAILED_MESSAGE)


def safe_progress(value, *, require_phase=False):
    """Project known enums, booleans, counters, and aggregate row exclusions."""
    if not isinstance(value, dict):
        raise ValueError("Refresh progress must be a presentation object.")
    result = {}
    if "phase" in value:
        if not isinstance(value["phase"], str) or value["phase"] not in PHASES:
            raise ValueError("Refresh progress has an unsupported phase.")
        result["phase"] = value["phase"]
    elif require_phase:
        raise ValueError("Refresh progress needs a known phase.")
    for field in COUNTERS:
        if field in value:
            counter = value[field]
            if type(counter) is not int or not 0 <= counter <= MAX_COUNTER:
                raise ValueError("Refresh progress has an invalid counter.")
            result[field] = counter
    if "known_conflicts" in result and result["known_conflicts"] > result.get("conflicts", 0):
        raise ValueError("Refresh progress has inconsistent known conflict totals.")
    if "excluded_reasons" in value:
        reasons = value["excluded_reasons"]
        if (
            type(reasons) is not dict
            or not 0 < len(reasons) <= len(ROW_EXCLUSION_REASONS)
            or any(
                reason not in ROW_EXCLUSION_REASONS or type(count) is not int
                or not 0 < count <= MAX_COUNTER
                for reason, count in reasons.items()
            )
            or sum(reasons.values()) != result.get("excluded")
            or result["excluded"] > result.get("checked", MAX_COUNTER)
        ):
            raise ValueError("Refresh progress has invalid row exclusion totals.")
        result["excluded_reasons"] = dict(reasons)
    for field, allowed in (("scope_issue_reasons", SCOPE_ISSUES), ("scope_recheck_reasons", RECHECK_REASONS)):
        if field not in value:
            continue
        reasons = value[field]
        if (type(reasons) is not dict or len(reasons) > len(allowed)
                or any(key not in allowed or type(number) is not int or not 0 < number <= MAX_COUNTER
                       for key, number in reasons.items())):
            raise ValueError("Refresh progress has invalid chat comparison reasons.")
        if field == "scope_issue_reasons" and sum(reasons.values()) != result.get("skipped_scope_sources", 0):
            raise ValueError("Refresh progress has inconsistent skipped chat comparison counts.")
        result[field] = dict(reasons)
    if "partial" in value:
        if type(value["partial"]) is not bool:
            raise ValueError("Refresh progress needs an exact coverage flag.")
        result["partial"] = value["partial"]
    if "member_snapshot" in value:
        status = value["member_snapshot"]
        if status not in ("saved", "partial", "unavailable", "failed"):
            raise ValueError("Refresh progress has an unsupported member snapshot result.")
        result["member_snapshot"] = status
    total = result.get("parts_total")
    if total is not None and any(
        result.get(field, 0) > total
        for field in ("parts_completed", "part_current", "skipped_parts")
    ):
        raise ValueError("Refresh progress exceeds its known source count.")
    rows = result.get("part_rows_total")
    if rows is not None and result.get("part_rows_processed", 0) > rows:
        raise ValueError("Refresh progress exceeds its known source row count.")
    return result
