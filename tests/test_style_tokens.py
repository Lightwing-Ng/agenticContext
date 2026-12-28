"""Regression tests for synchronized sibling-project color tokens.

Code version: v1.90.6-codex.0
"""

import hashlib
from pathlib import Path
import re
import struct

from scripts.build_web_fonts import FACE_NAMES, FACE_SHA256, checksum, extract_face
from app.web.token_registry import build_style_token_component_rows


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FONT_PATH = PROJECT_ROOT / "app/web/static/fonts/UniversNextforHSBC.ttc"
STYLE_PATH = PROJECT_ROOT / "app/web/static/style.css"
AGENT_SESSIONS_STYLE_PATH = PROJECT_ROOT / "app/web/static/agent-sessions.css"
EXPECTED_FACE_SHA256 = {
    "Bold": "78e041ed15c14b3347ce8778cf6e9360cf3c03e3ea6db959feecc24a786ec393",
    "Light": "fb63962132cb74c6193cb87c213f145483485eb71b6dd02c71cc1b99e3c29b6c",
    "LightItalic": "9ef5d41486539167e011f48814a48effb53fc31dc4345c82a603f70bc6666501",
    "Medium": "d657dccff328844e0f1bbef8622cb1d37b3f1ccb7146553d738056ceb9876866",
    "Regular": "13376b6923f0f48e659ac924daadb1627a04735e72310a757f802a2e5bfe386f",
    "Thin": "822280033b9d46a1f3110cf32047cb333108ff90352b8bbd8d15d9eea53bd951",
    "ThinItalic": "1f10597f20df775a7777417aa2ad312f554d40a03c6b0d2bc16f5a62df98d96a",
    "UltraLight": "a83c12df49fc84cc1cf8563d54fa27b09d2a2b14fa4073ec377902db0812124e",
    "UltraLightItalic": "6ecd693ac92032174e5259e85f36ca6a5b5d3379c0a6607a300220008ae94016",
}


def _stylesheet() -> str:
    return STYLE_PATH.read_text(encoding="utf-8")


def _agent_sessions_stylesheet() -> str:
    return AGENT_SESSIONS_STYLE_PATH.read_text(encoding="utf-8")


def test_process_list_catalog_publishes_the_production_component() -> None:
    rows = build_style_token_component_rows()
    process = next(row for row in rows if row["id"] == "process-list")
    assert process["sample_kind"] == "process-list"
    assert len(process["sample_steps"]) == 4
    assert len(process["tokens"]) == 15
    assert all(token["value"] for token in process["tokens"])
    catalog_template = (
        PROJECT_ROOT / "app/web/templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    stylesheet_version = re.match(r"/\* Code version: (v[\w.\-]+) \*/", _stylesheet())
    assert stylesheet_version is not None
    assert f"-style-{stylesheet_version[1]}" in catalog_template


def test_agent_session_scrollport_preserves_physical_effect_bleed() -> None:
    """Keep session-pill shadows inside their owning scrollport and outside its body."""
    stylesheet = _agent_sessions_stylesheet()
    base_start = stylesheet.index(".agent-execution-session-list {")
    base_rule = stylesheet[base_start:stylesheet.index("\n}", base_start)]
    list_start = stylesheet.index(".jury-page .agent-execution-session-list {")
    list_rule = stylesheet[list_start:stylesheet.index("\n}", list_start)]
    body_start = stylesheet.index(".agent-session-collapse > .ui-collapse-body {")
    body_rule = stylesheet[body_start:stylesheet.index("\n}", body_start)]

    for token in (
        "--agent-session-shadow-bleed-inline:",
        "--agent-session-shadow-bleed-block-end:",
        "padding: var(--agent-session-shadow-bleed-block-start)",
        "overflow-x: hidden;",
        "scroll-padding: var(--agent-session-shadow-bleed-block-start)",
    ):
        assert token in list_rule
    assert "overflow-y: auto;" in base_rule
    assert "margin-inline:" not in list_rule
    assert "overflow: visible;" in body_rule
    assert ".jury-page .secondary-button.agent-execution-session:hover," in stylesheet
    assert "    transform: none;" in stylesheet


def test_cache_metrics_reuse_the_foundation_surface_and_type_contract() -> None:
    """Keep Cache summary cards on the same Foundation surface as the live specimen."""
    stylesheet = _stylesheet()

    card_start = stylesheet.index(".foundation-metric-card.metric-card,")
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    accent_start = stylesheet.index(".foundation-metric-card.metric-card-accent strong {")
    accent_rule = stylesheet[accent_start:stylesheet.index("\n}", accent_start)]
    regular_start = stylesheet.index(".foundation-metric-card:not(.metric-card-accent) strong {")
    regular_rule = stylesheet[regular_start:stylesheet.index("\n}", regular_start)]
    progress_label_start = stylesheet.index(".foundation-metric-card .progress-metric-label {")
    progress_label_rule = stylesheet[
        progress_label_start:stylesheet.index("\n}", progress_label_start)
    ]

    for token in (
        "padding: 8px 8px 6px;",
        "border: 0;",
        "border-radius: 0;",
        "background: transparent;",
        "box-shadow: none;",
        "backdrop-filter: none;",
        "-webkit-backdrop-filter: none;",
    ):
        assert token in card_rule
    assert "workspace-article-background" not in card_rule
    for token in (
        "font-size: var(--font-metric-lg);",
        "font-weight: var(--font-weight-regular);",
        "text-align: center;",
        "background: none;",
        "color: var(--accent-text);",
    ):
        assert token in accent_rule
    assert "background: none;" in regular_rule
    assert "color: var(--text);" in regular_rule
    assert "font-size: var(--font-ui-md);" in progress_label_rule
    assert "line-height: 1.1;" in progress_label_rule
    assert "font-weight: var(--font-weight-regular);" in progress_label_rule


def test_typography_preserves_the_single_hsbc_western_typeface_contract() -> None:
    """Keep ordinary and technical UI on the sole approved Western typeface."""
    stylesheet = _stylesheet()

    expected_tokens = (
        '@font-face {',
        'font-family: "Univers Next for HSBC";',
        'src: url("/static/fonts/UniversNextforHSBC-Regular.ttf") format("truetype");',
        "--font-size-1: 11px;",
        "--font-size-2: 12px;",
        "--font-size-3: 13px;",
        "--font-size-4: 14px;",
        "--font-size-5: 15px;",
        "--font-size-6: 24px;",
        "--font-size-7: 32px;",
        "--font-size-8: 36px;",
        '--font-family-brand: "Univers Next for HSBC";',
        '--font-family-cjk: "PingFang SC", "PingFang TC", "PingFang HK", "Microsoft YaHei", "Microsoft JhengHei", "Hiragino Sans GB", "Noto Sans CJK SC", sans-serif;',
        '--font-family-base: var(--font-family-brand), var(--font-family-cjk);',
        '--font-family-technical: var(--font-family-base);',
        '--font-family-technical-mono: var(--font-family-technical);',
        '--font-family-mono-cjk: var(--font-family-technical);',
        '--font-family-mono: var(--font-family-technical);',
        '--font-mono: var(--font-family-mono);',
        "--font-ui-md: var(--font-size-4);",
        "--font-ui-lg: var(--font-size-5);",
        "--font-form-label: var(--font-size-5);",
        "--font-title-md: var(--font-size-6);",
        "--font-metric-xl: var(--font-size-8);",
        "--font-table-head: var(--font-size-3);",
        "--font-card-subtitle: var(--font-ui-lg);",
        "--font-metric-value: var(--font-metric-md);",
        "--field-title-font-size: var(--font-ui-lg);",
        "--field-title-line-height: normal;",
        "--field-title-letter-spacing: normal;",
        "--field-title-font-weight: var(--font-weight-regular);",
        "--field-title-color: var(--text);",
        "--font-numeric-fraction-scale: 0.76;",
    )
    for token in expected_tokens:
        assert token in stylesheet
    assert 'format("truetype-collection")' not in stylesheet


def test_runtime_sources_name_no_alternate_western_typeface() -> None:
    """Keep Univers Next for HSBC as the only named Western interface typeface."""
    approved_cjk_fallback = (
        '--font-family-cjk: "PingFang SC", "PingFang TC", "PingFang HK", '
        '"Microsoft YaHei", "Microsoft JhengHei", "Hiragino Sans GB", '
        '"Noto Sans CJK SC", sans-serif;'
    )
    app_root = PROJECT_ROOT / "app"
    runtime_paths = sorted(
        path
        for path in app_root.rglob("*")
        if path.suffix in {".css", ".html", ".js", ".py"}
        and "vendor" not in path.relative_to(PROJECT_ROOT).parts
        and "fonts" not in path.relative_to(PROJECT_ROOT).parts
    )
    forbidden_families = (
        "GDS Transport",
        "Helvetica",
        "Arial",
        "Georgia",
        "Inter",
        "Roboto",
        "Segoe UI",
        "San Francisco",
        "SF Pro",
        "SFMono",
        "SF Mono",
        "Menlo",
        "Monaco",
        "Consolas",
        "Liberation Mono",
        "Courier New",
        "Times New Roman",
        "ui-monospace",
        "system-ui",
        "sans-serif",
    )

    for path in runtime_paths:
        source = path.read_text(encoding="utf-8")
        if path == STYLE_PATH:
            assert source.count(approved_cjk_fallback) == 1
            source = source.replace(approved_cjk_fallback, "")
        for family in forbidden_families:
            pattern = rf"(?<![A-Za-z0-9_-]){re.escape(family)}(?![A-Za-z0-9_-])"
            assert re.search(pattern, source) is None, path
        assert re.search(r"font(?:-family)?\s*:[^;]*\bmonospace\b", source) is None, path


def test_hsbc_font_collection_is_present_and_checksum_pinned() -> None:
    """Keep the self-hosted HSBC font asset available after cross-platform pulls."""
    assert FONT_PATH.is_file()
    assert hashlib.sha256(FONT_PATH.read_bytes()).hexdigest() == (
        "e10a317b9da0016c24a9fce70ccbd33eb39458da15253d5abfe051d8cc33e21a"
    )


def test_standalone_web_fonts_preserve_every_approved_face() -> None:
    """Pin every derived face and verify deterministic TTC table extraction."""
    source = FONT_PATH.read_bytes()
    assert FACE_SHA256 == EXPECTED_FACE_SHA256
    for index, face in enumerate(FACE_NAMES):
        offset = struct.unpack_from(">I", source, 12 + index * 4)[0]
        path = FONT_PATH.with_name(f"UniversNextforHSBC-{face}.ttf")
        extracted = path.read_bytes()
        assert hashlib.sha256(extracted).hexdigest() == EXPECTED_FACE_SHA256[face]
        assert extracted == extract_face(source, offset)
        assert checksum(extracted) == 0xB1B0AFBA
        assert path.name in _stylesheet()


def test_routine_labels_use_restrained_font_weights() -> None:
    """Keep ordinary labels readable while reserving bold for explicit emphasis."""
    stylesheet = _stylesheet()

    expected_rules = {
        ".workspace-kicker,": "font-weight: var(--font-weight-semibold);",
        ".browser-session-panel-label {": "font-weight: var(--font-weight-regular);",
        ".field > span,": "font-weight: var(--field-title-font-weight);",
        ".field > .field-help {": "font-weight: var(--font-weight-regular);",
        ".cache-common-config-title {": "font-weight: var(--font-weight-regular);",
        ".cache-number-label {": "font-weight: var(--font-weight-regular);",
        ".summary-row dt {": "font-weight: var(--font-weight-regular);",
        ".events-table thead th {": "font-weight: var(--field-title-font-weight);",
    }

    for selector, declaration in expected_rules.items():
        selector_start = stylesheet.index(selector)
        selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
        assert declaration in selector_rule
        assert "font-weight: var(--font-weight-bold);" not in selector_rule

    for selector in (".cache-number-label {",):
        selector_start = stylesheet.index(selector)
        selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
        assert "font-size: var(--font-form-label);" in selector_rule

    field_start = stylesheet.index(".field > span,")
    field_rule = stylesheet[field_start:stylesheet.index("\n}", field_start)]
    assert "font-size: var(--field-title-font-size);" in field_rule
    help_start = stylesheet.index(".field > .field-help {")
    help_rule = stylesheet[help_start:stylesheet.index("\n}", help_start)]
    assert "font-size: var(--font-form-label);" in help_rule


def test_settings_fields_use_a_single_column_layout() -> None:
    """Keep every Settings category free of side-by-side field groups."""
    stylesheet = _stylesheet()

    assert ".settings-category-panel .field-grid {" in stylesheet
    assert "grid-template-columns: minmax(0, 1fr);" in stylesheet


def test_settings_layout_dimensions_reuse_the_sibling_width_contract() -> None:
    """Keep Settings content and controls on the shared 640px and 384px tokens."""
    stylesheet = _stylesheet()

    for token in (
        "--layout-content-width: 640px;",
        "--layout-control-width: 384px;",
        "--layout-physical-effect-bleed: 48px;",
        "--settings-general-option-max-width: var(--layout-content-width);",
        "--settings-action-package-max-width: var(--layout-content-width);",
        "--settings-form-shell-max-width: var(--layout-content-width);",
        "--settings-form-control-max-width: var(--layout-control-width);",
        "--style-token-demo-width: var(--layout-control-width);",
    ):
        assert token in stylesheet

    for fragment in (
        "#settings_workspace .workspace-summary-card.workspace-article-card > .report-heading-row {",
        ".settings-category-shell {",
        "width: min(100%, var(--layout-content-width));",
        ".settings-category-panel .field-grid {",
        ".settings-category-panel .field {",
        "width: min(100%, var(--settings-form-control-max-width));",
        ".settings-category-panel > .shadow-backup-section,",
        ".settings-action-package,",
        ".cache-common-config {\n    overflow: visible;",
        ".settings-shell-style-tokens > .settings-summary-card {",
        ".settings-content-scrollport {",
        "margin-inline-start: calc(-1 * var(--layout-physical-effect-bleed));",
        "padding-inline-start: var(--layout-physical-effect-bleed);",
        "#settings_workspace .workspace-summary-card.workspace-article-card {\n    display: flex;",
    ):
        assert fragment in stylesheet


def test_settings_execution_option_reuses_the_sibling_form_contract() -> None:
    """Keep the execution-option specimen aligned with the sibling Settings form."""
    stylesheet = _stylesheet()

    expected_fragments = (
        "--settings-general-option-radius: var(--radius-soft);",
        "--settings-general-option-pad-block: 14px;",
        "--settings-general-option-pad-inline: 16px;",
        "--settings-general-option-background: var(--glass-surface-background-strong);",
        "--settings-general-option-border: 0.5px solid color-mix(in srgb, var(--theme-text) 8%, transparent);",
        ".settings-general-form {",
        "display: grid;",
        "gap: 12px;",
        "width: min(100%, var(--settings-general-option-max-width));",
        ".settings-general-option {",
        "grid-template-columns: auto 1fr;",
        "padding: var(--settings-general-option-pad-block) var(--settings-general-option-pad-inline);",
        "transition: background-color 180ms var(--motion-standard), border-color 180ms var(--motion-standard), box-shadow 180ms var(--motion-standard);",
        ".settings-general-option input {",
        "accent-color: var(--theme-accent-primary);",
        ".settings-general-option:has(input:checked) {",
        "box-shadow: inset 0 0 0 1px var(--theme-accent-primary);",
        ".settings-general-option-title {",
        "font-size: var(--font-form-control);",
        ".settings-general-option-desc {",
        "font-weight: var(--font-weight-regular);",
        '.style-token-demo[data-style-token-density="tight"] .settings-general-option,',
    )
    for fragment in expected_fragments:
        assert fragment in stylesheet

    for removed_token in (
        "--settings-general-option-gap",
        "--settings-general-option-padding",
    ):
        assert removed_token not in stylesheet


def test_chart_tooltip_title_uses_the_medium_weight_token() -> None:
    """Keep the Style tokens tooltip title on the shared 500 weight."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".chart-tooltip-title {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "font-weight: var(--font-weight-medium);" in selector_rule
    assert "font-weight: var(--font-weight-semibold);" not in selector_rule


def test_field_titles_and_scrollable_headers_use_the_agent_reference_role() -> None:
    """Keep annotated titles on the exact Agent form-field typography role."""
    stylesheet = _stylesheet()
    for selector, color_token in (
        (".browser-filter-field > span {", "--field-title-color"),
        (".events-table thead th {", "--scrollable-data-table-header-color"),
        (".style-token-component-kicker {", "--field-title-color"),
        (".style-token-shared-select-field > span:first-child,", "--field-title-color"),
    ):
        selector_start = stylesheet.index(selector)
        selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
        for declaration in (
            "font-size: var(--field-title-font-size);",
            "line-height: var(--field-title-line-height);",
            "letter-spacing: var(--field-title-letter-spacing);",
            "font-weight: var(--field-title-font-weight);",
        ):
            assert declaration in selector_rule
        assert f"color: var({color_token});" in selector_rule


def test_form_inputs_use_regular_weight_brand_text() -> None:
    """Keep path and numeric values on the sole Western typeface."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index('input[type="text"],\ninput[type="number"] {')
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "font-family: var(--font-family-base);" in selector_rule
    assert "font-weight: var(--font-weight-regular);" in selector_rule


def test_formatted_number_inputs_use_the_annotated_light_weight() -> None:
    """Apply the lighter numeric treatment through the reusable number-field owner."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index("input.formatted-number-input {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "font-weight: 300;" in selector_rule


def test_danger_zone_actions_align_to_the_card_end() -> None:
    """Keep every destructive Settings action aligned to its card edge."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".danger-zone form {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "display: flex;" in selector_rule
    assert "justify-content: flex-end;" in selector_rule


def test_cache_sidebar_cards_and_url_inputs_use_the_shared_control_treatment() -> None:
    """Keep shared configuration tactile and URL values on the brand face."""
    stylesheet = _stylesheet()

    cache_card_start = stylesheet.index(".cache-common-config--physical {")
    cache_card_rule = stylesheet[cache_card_start:stylesheet.index("\n}", cache_card_start)]
    url_input_start = stylesheet.index('input[type="url"].text-input-control {')
    url_input_rule = stylesheet[url_input_start:stylesheet.index("\n}", url_input_start)]
    action_row_start = stylesheet.index('.page[data-cache-source="grok"] .sidebar-action-row {')
    action_row_rule = stylesheet[action_row_start:stylesheet.index("\n}", action_row_start)]
    action_slot_start = stylesheet.index(".cache-action-row {")
    action_slot_rule = stylesheet[action_slot_start:stylesheet.index("\n}", action_slot_start)]
    action_slot_buttons_start = stylesheet.index(".cache-action-row .sidebar-form-stop,")
    action_slot_buttons_rule = stylesheet[
        action_slot_buttons_start:stylesheet.index("\n}", action_slot_buttons_start)
    ]

    for token in (
        "border: var(--frosted-glass-border);",
        "background: var(--frosted-glass-background);",
        "box-shadow: var(--frosted-glass-shadow),",
        "backdrop-filter: var(--frosted-glass-blur);",
    ):
        assert token in cache_card_rule

    assert "font-family: var(--font-family-base);" in url_input_rule
    assert "font-weight: var(--font-weight-regular);" in url_input_rule
    assert "padding-block: 10px;" in action_row_rule
    assert "grid-template-columns: minmax(0, 1fr);" in action_slot_rule
    assert "grid-column: 1;" in action_slot_buttons_rule
    assert "justify-self: end;" in action_slot_buttons_rule


def test_settings_directory_picker_uses_the_folder_icon() -> None:
    """Keep directory picker buttons compact and backed by the local folder asset."""
    stylesheet = _stylesheet()

    assert ".settings-directory-choose-icon {" in stylesheet
    assert "width: var(--settings-round-icon-button-size);" in stylesheet
    assert "height: var(--settings-round-icon-button-icon-size);" in stylesheet
    assert 'mask: url("/static/images/folder.fill.svg") center/contain no-repeat;' in stylesheet


def test_settings_directory_browser_has_one_bounded_scroll_owner() -> None:
    """Keep the local folder dialog responsive without nested page scrolling."""
    stylesheet = _stylesheet()
    dialog_start = stylesheet.index(".settings-directory-browser-dialog {")
    dialog_rule = stylesheet[dialog_start:stylesheet.index("\n}", dialog_start)]
    list_start = stylesheet.index(".settings-directory-browser-list-shell {")
    list_rule = stylesheet[list_start:stylesheet.index("\n}", list_start)]

    assert "max-height: min(720px, calc(var(--viewport-block-size) - 32px));" in dialog_rule
    assert "overflow: hidden;" in dialog_rule
    assert "overflow-y: auto;" in list_rule
    assert "overscroll-behavior: contain;" in list_rule
    assert "width: min(calc(100% - 20px), 720px);" in stylesheet
    assert 'mask: url("/static/images/folder.fill.svg") center/contain no-repeat;' in stylesheet


def test_cache_status_message_hangs_under_the_account_label() -> None:
    """Keep wrapped readiness copy aligned after the leading status icon."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index('.browser-session-status-message[data-role="browser-session-message"] {')
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "--browser-session-status-indent: calc(" in selector_rule
    assert "var(--browser-session-status-checkmark-size)" in selector_rule
    assert "var(--browser-session-status-item-gap)" in selector_rule
    assert "margin: 0;" in selector_rule
    assert "padding-inline-start: var(--browser-session-status-indent);" in selector_rule
    assert "text-indent: 0;" in selector_rule

    copy_start = stylesheet.index(".browser-session-status-copy {")
    copy_rule = stylesheet[copy_start:stylesheet.index("\n}", copy_start)]
    assert "--browser-session-status-checkmark-size: 18px;" in copy_rule
    assert "--browser-session-status-item-gap: 8px;" in copy_rule

    item_start = stylesheet.index(".browser-session-status-item {")
    item_rule = stylesheet[item_start:stylesheet.index("\n}", item_start)]
    assert "align-items: center;" in item_rule
    assert "gap: var(--browser-session-status-item-gap);" in item_rule

    checkmark_start = stylesheet.index(
        ".browser-session-status-item .browser-session-status-checkmark {"
    )
    checkmark_rule = stylesheet[checkmark_start:stylesheet.index("\n}", checkmark_start)]
    assert "width: var(--browser-session-status-checkmark-size);" in checkmark_rule
    assert "height: var(--browser-session-status-checkmark-size);" in checkmark_rule


def test_cache_sidebar_parameter_grids_use_one_field_per_row() -> None:
    """Prevent cache sidebar parameter fields from sharing a horizontal row."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".sidebar-section .field-grid {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "grid-template-columns: minmax(0, 1fr);" in selector_rule


def test_browser_grid_cards_stretch_to_the_row_height() -> None:
    """Keep media cards bottom-aligned when their content heights differ."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".browser-gallery {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "align-items: stretch;" in selector_rule


def test_settings_action_packages_reuse_the_sibling_composite_card() -> None:
    """Keep Settings action surfaces on the sibling composite-card pattern."""
    stylesheet = _stylesheet()

    expected_fragments = (
        ".settings-action-package {",
        "grid-template-columns: 36px minmax(0, 1fr);",
        "--settings-action-package-row-gap: 8px;",
        "--settings-action-package-max-width: var(--layout-content-width);",
        "background: var(--settings-action-package-background);",
        "border: var(--settings-action-package-border);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
        ".settings-action-package-icon-shell {",
        ".settings-action-package-copy {",
        "display: contents;",
        ".settings-action-package-live-marker {",
        "--settings-action-package-live-marker-duration: var(--live-marker-duration);",
        "@keyframes live-marker-breath {",
        ".settings-action-package-form {",
        "justify-self: end;",
        ".settings-action-package:has(.settings-service-name) {",
        ".settings-agent-terminal-authorization-status {",
        ".settings-agent-terminal-authorization-status[hidden] {",
        ".settings-inline-button-primary {",
        ".style-token-action-package-live-control {",
        ".style-token-action-package-live-label {",
    )
    for fragment in expected_fragments:
        assert fragment in stylesheet

    inline_button_start = stylesheet.index(".settings-inline-button-primary {")
    inline_button_rule = stylesheet[
        inline_button_start:stylesheet.index("\n}", inline_button_start)
    ]
    for fragment in (
        "min-height: var(--primary-button-min-height);",
        "padding: var(--primary-button-pad-block) var(--primary-button-pad-inline);",
        "border: var(--primary-button-border);",
        "background: var(--primary-button-background);",
        "color: var(--primary-button-color);",
        "font-weight: var(--primary-button-font-weight);",
    ):
        assert fragment in inline_button_rule


def test_style_token_resizer_reuses_the_sibling_surface_resizer_contract() -> None:
    """Keep the Style tokens split control glassy, keyboard-reachable, and bounded."""
    stylesheet = _stylesheet()

    expected_fragments = (
        ".surface-resizer {",
        "touch-action: none;",
        ".surface-resizer--inline {",
        "cursor: col-resize;",
        ".surface-resizer--inline::after {",
        "width: var(--surface-resizer-handle-short);",
        "height: var(--surface-resizer-handle-long);",
        ".settings-shell-style-tokens > .style-token-shell {",
        "display: flex;",
        ".settings-shell-style-tokens > .style-token-shell > .style-token-list {",
        "overflow: auto;",
    )
    for fragment in expected_fragments:
        assert fragment in stylesheet


def test_light_color_tokens_match_the_sibling_theme() -> None:
    """Keep the light palette aligned with antigravity/config.toml."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--theme-background: #ffffff;",
        "--theme-panel: rgba(255, 255, 255, 0.68);",
        "--theme-panel-strong: rgba(255, 255, 255, 0.82);",
        "--theme-text: #0b0c0c;",
        "--theme-muted: #505a5f;",
        "--theme-accent-primary: #0055cc;",
        "--theme-accent-secondary: #ff2f92;",
        "--theme-accent-positive: #16a34a;",
        "--theme-error: #c81e1e;",
        "--theme-error-strong: #991b1b;",
        "--theme-warning: #f4c542;",
        "--theme-warning-text: #6b5200;",
        "--theme-success: #16a34a;",
    )

    for token in expected_tokens:
        assert token in stylesheet

def test_dark_color_tokens_match_the_sibling_theme() -> None:
    """Keep the dark palette aligned with Worthward's config.toml."""
    stylesheet = _stylesheet()
    for selector in (
        ':root:not([data-theme-override="light"])',
        ':root[data-theme-override="dark"]',
        ':root[data-style-token-reference-skin]:not([data-theme-override="light"])',
    ):
        rules = re.findall(re.escape(selector) + r"\s*\{([^{}]+)\}", stylesheet)
        assert rules
        highlights = [
            value.strip()
            for rule in rules
            for value in re.findall(r"--theme-glass-highlight:([^;]+);", rule)
        ]
        assert highlights == ["rgba(255, 255, 255, 0.02)"]

    expected_tokens = (
        "--theme-background: #0b0c0c;",
        "--theme-panel: rgba(255, 255, 255, 0.04);",
        "--theme-panel-strong: rgba(255, 255, 255, 0.08);",
        "--theme-text: #f3f4f6;",
        "--theme-muted: #94a3b8;",
        "--theme-accent-primary: #0055cc;",
        "--theme-accent-secondary: #f472b6;",
        "--theme-accent-positive: #2fff9c;",
        "--theme-error: #ef4444;",
        "--theme-error-strong: #b91c1c;",
        "--theme-warning: #f4c542;",
        "--theme-warning-text: #f4c542;",
        "--theme-success: #2fff9c;",
    )

    for token in expected_tokens:
        assert token in stylesheet


def test_theme_toggle_and_session_view_use_sibling_pressed_controls() -> None:
    """Keep global appearance and session mode controls on the sibling interaction pattern."""
    stylesheet = _stylesheet()

    expected_fragments = (
        '.global-theme-toggle[data-effective-theme="light"] .icon {',
        'mask-image: url("/static/images/moon.fill.svg");',
        '.global-theme-toggle[data-effective-theme="dark"] .icon {',
        'mask-image: url("/static/images/sun.max.fill.svg");',
        '.browser-session-control-button[aria-pressed="true"] {',
        "transform: translateY(1px) scale(0.985);",
        ':root:not([data-theme-override="light"]) {',
        ':root[data-theme-override="dark"] {',
    )
    for fragment in expected_fragments:
        assert fragment in stylesheet


def test_synchronized_color_aliases_cover_interactive_surfaces() -> None:
    """Protect aliases that let components consume the shared palette."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--accent-focus-ring: color-mix(in srgb, var(--accent) 16%, transparent);",
        "--accent-focus-glow: color-mix(in srgb, var(--accent) 18%, transparent);",
        "--color-success: var(--theme-success);",
        "--color-error: var(--theme-error);",
        "--color-warning: var(--theme-warning);",
        "--glass-mask-background: var(--glass-surface-background-strong);",
    )

    for token in expected_tokens:
        assert token in stylesheet


def test_non_pill_corner_radii_use_the_shared_ten_pixel_value() -> None:
    """Keep ordinary rounded surfaces at 10px while preserving pill and circle shapes."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--radius-panel: 10px;",
        "--radius-soft: var(--radius-panel);",
        "--strategy-stepper-radius: var(--radius-soft);",
        "--workspace-modal-radius: var(--radius-panel);",
        "--browser-media-frame-radius: var(--radius-panel);",
        "border-radius: var(--browser-media-frame-radius, var(--radius-panel));",
        "border-radius: 0 0 var(--radius-panel) var(--radius-panel);",
        "border-radius: var(--radius-panel) var(--radius-panel) 0 0;",
        "border-radius: var(--radius-panel) 0 0 var(--radius-panel);",
    )
    for token in expected_tokens:
        assert token in stylesheet

    assert "border-radius: 10px;" not in stylesheet
    assert "--radius-soft: 10px;" not in stylesheet

    filter_trigger_start = stylesheet.index(".scrollable-data-table-filter-trigger {")
    filter_trigger_rule = stylesheet[
        filter_trigger_start:stylesheet.index("\n}", filter_trigger_start)
    ]
    assert "border-radius: 6px;" in filter_trigger_rule
    assert stylesheet.count("border-radius: 6px;") == 1

    for non_shared_radius in ("8px", "9px", "12px", "18px", "20px", "24px", "30px"):
        assert f"border-radius: {non_shared_radius};" not in stylesheet


def test_sidebar_actions_consume_shared_semantic_tokens() -> None:
    """Keep the cache controls on the sibling project's tokenized button system."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--sidebar-action-primary-background: var(--theme-accent-primary);",
        "--sidebar-action-primary-background-disabled: color-mix(in srgb, var(--theme-muted) 28%, transparent);",
        "--sidebar-action-danger-background: var(--theme-error-translucent);",
        "--sidebar-action-danger-background-hover: var(--theme-error);",
        "--sidebar-action-danger-color: var(--theme-error-strong);",
        "background: var(--sidebar-action-primary-background);",
        "background: var(--sidebar-action-danger-background);",
        "box-shadow: 0 0 0 3px var(--accent-focus-ring);",
    )

    for token in expected_tokens:
        assert token in stylesheet


def test_cache_stop_button_is_borderless_in_every_interactive_state() -> None:
    """Keep the Cache stop action on a borderless danger-button treatment."""
    stylesheet = _stylesheet()
    stop_start = stylesheet.index(".stop-button {")
    stop_rule = stylesheet[stop_start:stylesheet.index("\n}", stop_start)]
    stop_hover_start = stylesheet.index(".stop-button:hover,")
    stop_hover_rule = stylesheet[
        stop_hover_start:stylesheet.index("\n}", stop_hover_start)
    ]

    assert "border-width: 0;" in stop_rule
    assert "border-color: transparent;" in stop_rule
    assert "border-color: transparent;" in stop_hover_rule


def test_sidebar_shell_and_dock_consume_shared_material_tokens() -> None:
    """Keep every sidebar on the Agent reference shell and the Dock on shared glass."""
    stylesheet = _stylesheet()
    sidebar_start = stylesheet.index(
        "\n.sidebar {\n    flex: 0 0 var(--sidebar-shell-width);"
    ) + 1
    sidebar_rule = stylesheet[sidebar_start:stylesheet.index("\n}", sidebar_start)]

    expected_tokens = (
        ".sidebar {",
        ".sidebar-dock {",
        ".sidebar-dock-item.is-active {",
        "color: var(--accent-text);",
        ".sidebar-toggle {",
        "border: var(--settings-round-icon-button-border);",
        "[hidden] {",
        "display: none !important;",
        ".sidebar-section > .section-heading {",
        "position: relative;",
        "min-height: var(--settings-round-icon-button-size);",
        "padding-right: 0;",
        ".section-heading > .cache-source-switcher-combobox {",
        "flex: 1 1 100%;",
        "width: 100%;",
        ".sidebar-section > .section-heading > .cache-phase-live-marker {",
        "right: 38px;",
        "pointer-events: none;",
    )

    for token in expected_tokens:
        assert token in stylesheet

    for declaration in (
        "flex: 0 0 var(--sidebar-shell-width);",
        "padding: var(--sidebar-shell-padding);",
        "border: var(--sidebar-shell-border);",
        "border-radius: var(--sidebar-shell-radius);",
        "background: var(--sidebar-shell-background);",
        "box-shadow: var(--sidebar-shell-shadow);",
        "backdrop-filter: var(--sidebar-shell-blur);",
        "-webkit-backdrop-filter: var(--sidebar-shell-blur);",
    ):
        assert declaration in sidebar_rule
    overlay_start = stylesheet.index("@media (max-width: 900px) {", sidebar_start)
    overlay_sidebar_start = stylesheet.index("    .sidebar {", overlay_start)
    overlay_sidebar_rule = stylesheet[
        overlay_sidebar_start:stylesheet.index("\n    }", overlay_sidebar_start)
    ]
    assert "padding: var(--sidebar-shell-overlay-padding);" in overlay_sidebar_rule


def test_sidebar_titles_reuse_sibling_hero_tokens() -> None:
    """Keep sidebar titles aligned with the sibling project's shared hero rail."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--font-card-title: var(--font-title-md);",
        "--workspace-title-rail-control-height: var(--settings-round-icon-button-size);",
        "--workspace-title-rail-collapsed-pad-inline-start: calc(var(--settings-round-icon-button-size) + 22px);",
        "font-size: var(--font-card-title);",
        "line-height: 1.18;",
        "letter-spacing: 0;",
        ".sidebar .hero {",
        "margin-bottom: 24px;",
        "min-height: var(--workspace-title-rail-control-height);",
    )

    for token in expected_tokens:
        assert token in stylesheet

    assert ".hero::after" not in stylesheet


def test_cache_source_heading_uses_the_shared_picker_and_live_marker() -> None:
    """Keep the cache heading aligned while live status uses the shared marker."""
    stylesheet = _stylesheet()

    expected_tokens = (
        "--live-marker-core-size: 6px;",
        "--live-marker-inner-ring-size: 16px;",
        "--live-marker-outer-ring-size: 24px;",
        "--live-marker-inner-start-scale: 0.375;",
        "--live-marker-outer-start-scale: 0.25;",
        "--live-marker-duration: 1.8s;",
        "--live-marker-stagger: 0.9s;",
        "--cache-phase-live-marker-size: var(--live-marker-core-size);",
        "--cache-phase-live-marker-color: var(--theme-accent-positive);",
        ".section-heading > .cache-source-switcher-combobox {",
        "flex: 1 1 auto;",
        ".cache-source-switcher-combobox.is-cache-source-menu-open .cache-source-switcher-dropdown {",
        ".cache-phase-live-marker {",
        "0 0 0 var(--live-marker-core-halo-size) color-mix(in srgb, var(--live-marker-color) 18%, transparent),",
        "@keyframes live-marker-breath {",
    )

    for token in expected_tokens:
        assert token in stylesheet

    for retired_motion in (
        "cachePhaseLiveBreath",
        "agentActivityLiveBreathInner",
        "statusChipHeartbeat",
        "statusProgressIndeterminate",
        "cacheTrainingProgressPending",
    ):
        assert retired_motion not in stylesheet


def test_events_table_consumes_shared_scrollable_table_tokens() -> None:
    """Protect the shared resource table against drifting away from sibling table tokens."""
    stylesheet = _stylesheet()

    expected_tokens = (
        ".events-table-shell {",
        "background: var(--frosted-glass-background);",
        "border: var(--frosted-glass-border);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
        "padding: var(--scrollable-data-table-header-padding);",
        "padding: var(--scrollable-data-table-cell-padding);",
        "color: var(--scrollable-data-table-header-color);",
        "background: var(--scrollable-data-table-row-background);",
        "background: var(--scrollable-data-table-row-background-alt);",
    )

    for token in expected_tokens:
        assert token in stylesheet

    assert ".events-page-button" not in stylesheet
    assert ".events-page-indicator" not in stylesheet


def test_cache_dock_direct_link_and_gallery_use_shared_tokens() -> None:
    """Protect the direct cache dock link and local media browser compatibility layer."""
    stylesheet = _stylesheet()

    expected_tokens = (
        ".sidebar-dock:has(> .sidebar-dock-item:nth-child(1).is-active)",
        ".sidebar-dock:has(> .sidebar-dock-item:nth-child(4).is-active)",
        ".cache-source-mark::before",
        "mask-image: var(--cache-source-mark);",
        "background-color: currentColor;",
        ".cache-source-mark.is-full-color::before",
        "background: var(--cache-source-mark) center / contain no-repeat;",
        "mask-image: none;",
        ".dock-icon-chats",
        "mask: url(\"/static/images/arrow.down.message.fill.svg\")",
        ".dock-icon-cache",
        "mask: url(\"/static/images/photo.badge.arrow.down.fill.svg\")",
        ".dock-icon-local-resources",
        "mask: url(\"/static/images/photo.stack.svg\")",
        ".browser-empty-icon::before",
        ".browser-gallery",
        "grid-template-columns: repeat(4, minmax(0, 1fr));",
        ".browser-media-remove[hidden]",
        ".browser-dialog::backdrop",
        "--browser-media-viewer-control-gap: clamp(12px, 1.5vw, 18px);",
        ".browser-video-nav-button:first-child",
        ".browser-video-nav-button:last-child",
        "top: calc(var(--browser-media-frame-radius) - (var(--browser-media-viewer-control-size) / 2));",
        "background: var(--frosted-glass-background);",
        "border: var(--frosted-glass-border);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
        "@media (prefers-reduced-motion: reduce)",
    )

    for token in expected_tokens:
        assert token in stylesheet

    for removed_menu_selector in (
        ".sidebar-dock-cache-menu",
        ".sidebar-dock-cache-trigger",
        ".sidebar-dock-cache-dropdown",
        ".sidebar-dock-cache-option",
    ):
        assert removed_menu_selector not in stylesheet


def test_waiting_feedback_uses_the_sibling_vector_spinner_and_modal() -> None:
    """Keep waiting states informative and aligned with the sibling workspace dialog."""
    stylesheet = _stylesheet()

    expected_tokens = (
        ".suggestion-loading-spinner {",
        ".suggestion-loading-spinner[hidden] {",
        "display: none;",
        'mask: url("/static/images/loading.spinner.svg") center/contain no-repeat;',
        "animation: ticker-suggestion-loading 700ms linear infinite;",
        ".workspace-modal-overlay {",
        "place-items: center;",
        ".workspace-modal-dialog {",
        "minmax(var(--workspace-modal-title-row-min-height), auto)",
        "var(--workspace-modal-icon-size)",
        "minmax(0, 1fr)",
        ".workspace-modal-title {",
        "grid-row: 1;",
        ".workspace-modal-icon {",
        "grid-row: 2;",
        ".workspace-modal-copy {",
        ".browser-media-loading-notice {",
        ".shadow-backup-status-spinner {",
    )

    for token in expected_tokens:
        assert token in stylesheet


def test_browser_session_refresh_uses_the_modal_dialog_banner_message() -> None:
    """Match the sibling floating modal banner for completed session refreshes."""
    stylesheet = _stylesheet()

    for token in (
        ".browser-session-refresh-banner {",
        ".notice-floating-banner-global.browser-session-refresh-banner {",
        "animation-name: browserSessionRefreshBannerFadeIn;",
        "minmax(var(--workspace-modal-title-row-min-height), auto)",
        "var(--workspace-modal-icon-size)",
        "minmax(0, 1fr)",
        "padding: var(--workspace-modal-pad-block) var(--workspace-modal-pad-inline);",
        ".browser-session-refresh-banner-icon {",
        'mask: url("/static/images/info.circle.fill.svg") center/contain no-repeat;',
        ".browser-session-refresh-banner-heading {",
        ".browser-session-refresh-banner-copy {",
    ):
        assert token in stylesheet


def test_inline_notice_banner_keeps_copy_wide_and_status_chip_compact() -> None:
    """Keep icon-free inline notices readable beside their status chip."""
    stylesheet = _stylesheet()
    inline_start = stylesheet.index(".notice-inline-banner {")
    inline_rule = stylesheet[inline_start:stylesheet.index("\n}", inline_start)]

    for token in (
        "grid-template-columns: minmax(0, 1fr) auto;",
        "column-gap: var(--workspace-modal-column-gap);",
    ):
        assert token in inline_rule

    assert ".notice-inline-banner > .notice-floating-copy {" in stylesheet
    assert ".notice-inline-banner > .status-chip {" in stylesheet
    assert "grid-column: 1;" in stylesheet[stylesheet.index(".notice-inline-banner > .notice-floating-copy {"):]
    assert "justify-self: end;" in stylesheet[stylesheet.index(".notice-inline-banner > .status-chip {"):]
    assert "grid-template-columns: minmax(0, 1fr);" in stylesheet[stylesheet.index("@media (max-width: 560px)"):]


def test_browser_session_controls_use_standard_round_buttons_and_frosted_tooltips() -> None:
    """Render session mode controls as round icon buttons with structured tooltips."""
    stylesheet = _stylesheet()
    rule_start = stylesheet.index(".browser-session-control-button {")
    rule = stylesheet[rule_start:stylesheet.index("\n}", rule_start)]

    for token in (
        "width: var(--settings-round-icon-button-size);",
        "height: var(--settings-round-icon-button-size);",
        "border: var(--settings-round-icon-button-border);",
        "border-radius: var(--settings-round-icon-button-radius);",
        "background: var(--settings-round-icon-button-background);",
        "box-shadow: var(--settings-round-icon-button-shadow);",
        "color: var(--settings-round-icon-button-color);",
    ):
        assert token in rule

    for token in (
        ".browser-session-control-tooltip {",
        "border: var(--tooltip-border);",
        "background: var(--tooltip-background);",
        "box-shadow: var(--tooltip-shadow);",
        "backdrop-filter: var(--tooltip-blur);",
        "opacity: 0;",
        "visibility: hidden;",
        ".browser-session-control-button:hover > .browser-session-control-tooltip,",
        ".browser-session-control-button:focus-visible > .browser-session-control-tooltip {",
        ".browser-session-control-tooltip-title {",
        ".browser-session-control-tooltip-copy {",
    ):
        assert token in stylesheet

    assert ".browser-session-view-icon {" in stylesheet
    assert 'mask: url("/static/images/text.line.magnify.svg") center/contain no-repeat;' in stylesheet
    assert ".browser-session-refresh-icon {" in stylesheet
    assert 'mask: url("/static/images/icloud.and.arrow.down.svg") center/contain no-repeat;' in stylesheet
    assert ".browser-session-refresh-button::after" not in stylesheet
    assert ".browser-result-controls > .browser-session-back-link {" in stylesheet


def test_chatgpt_prompt_expands_vertically_inside_its_media_card() -> None:
    """Keep prompt expansion inline, width-stable, and aligned with sibling round controls."""
    stylesheet = _stylesheet()
    gallery_start = stylesheet.index(".browser-gallery {")
    gallery_rule = stylesheet[gallery_start:stylesheet.index("\n}", gallery_start)]

    expected_tokens = (
        ".browser-media-prompt {",
        ".browser-media-prompt-expand {",
        ".browser-media-prompt-expand[hidden] {",
        "border-radius: 50%;",
        'mask: url("/static/images/rectangle.expand.vertical.svg") center/contain no-repeat;',
        'mask-image: url("/static/images/rectangle.compress.vertical.svg");',
        ".browser-media-prompt-preview {",
        "max-height: 4.2em;",
        ".browser-media-prompt.is-expanded .browser-media-prompt-preview {",
        ".browser-media-prompt.is-fully-visible .browser-media-prompt-preview::after {",
        "max-height: min(42rem, 70svh);",
        "overflow-y: auto;",
        ".browser-media-prompt-markdown blockquote {",
        ".browser-media-prompt-markdown pre {",
    )

    for token in expected_tokens:
        assert token in stylesheet

    assert "align-items: stretch;" in gallery_rule
    assert ".browser-prompt-dialog {" not in stylesheet


def test_prompt_label_matches_card_metadata_label_on_one_line() -> None:
    """Keep the prompt heading aligned with metadata terms without wrapping."""
    stylesheet = _stylesheet()
    label_start = stylesheet.index(".browser-media-prompt-label {")
    label_rule = stylesheet[label_start:stylesheet.index("\n}", label_start)]

    for token in (
        "display: block;",
        "color: var(--theme-muted);",
        "font-size: var(--font-ui-xs);",
        "font-weight: var(--font-weight-semibold);",
        "line-height: 1.35;",
        "white-space: nowrap;",
    ):
        assert token in label_rule

    prompt_start = stylesheet.index(".browser-media-prompt {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]
    assert "margin: 0 0 10px;" in prompt_rule
    assert "padding: 8px 11px 9px;" in prompt_rule


def test_browser_media_actions_use_standard_round_icon_controls() -> None:
    """Keep Safari, copy, and file-manager actions visually consistent."""
    stylesheet = _stylesheet()

    expected_tokens = (
        ".browser-media-card {",
        "overflow: visible;",
        ".browser-media-card:hover,",
        "z-index: var(--layer-control-affordance);",
        ".browser-media-round-action {",
        "width: var(--settings-round-icon-button-size);",
        "height: var(--settings-round-icon-button-size);",
        "border-radius: 50%;",
        'mask: url("/static/images/safari.svg") center/contain no-repeat;',
        'mask: url("/static/images/finder.svg") center/contain no-repeat;',
        ".browser-media-reveal.is-revealed {",
        "border-radius: 0 0 var(--radius-panel) var(--radius-panel);",
        "border-radius: var(--radius-panel) var(--radius-panel) 0 0;",
        "border-radius: var(--radius-panel) 0 0 var(--radius-panel);",
    )

    for token in expected_tokens:
        assert token in stylesheet

    assert ".browser-media-source-link-label {" not in stylesheet
    assert ".browser-media-source-link-url," not in stylesheet


def test_browser_view_dock_switches_between_grid_and_list_layouts() -> None:
    """Keep media view controls aligned with the existing frosted dock system."""
    stylesheet = _stylesheet()

    expected_tokens = (
        ".browser-view-dock {",
        "--browser-view-dock-item-step: calc(var(--settings-round-icon-button-size) + 6px);",
        ".browser-view-dock::before {",
        "width: var(--settings-round-icon-button-size);",
        "transform: translateX(var(--browser-view-active-shift, 0px));",
        ".browser-view-dock-item {",
        "width: var(--settings-round-icon-button-size);",
        "height: var(--settings-round-icon-button-size);",
        ".browser-view-dock-item.is-active {",
        "transform: none;",
        "width: var(--settings-round-icon-button-icon-size);",
        "height: var(--settings-round-icon-button-icon-size);",
        'mask: url("/static/images/rectangle.grid.1x3.fill.svg") center/contain no-repeat;',
        'mask: url("/static/images/rectangle.grid.3x2.fill.svg") center/contain no-repeat;',
        '.browser-gallery[data-view="list"] {',
        '.browser-gallery[data-view="list"] .browser-media-open {',
        "grid-column: 1 / 3;",
        "grid-row: 1 / 4;",
        "grid-template-columns: 168px minmax(0, 1fr);",
        "grid-template-rows: subgrid;",
        "grid-template-rows: auto minmax(90px, 1fr) auto;",
        "place-items: center;",
        "object-fit: contain;",
        '.browser-gallery[data-view="list"] .browser-media-card-body {',
        "grid-row: 1;",
        "align-content: start;",
        "align-items: start;",
        "padding: 12px 14px 4px;",
        "grid-template-columns: 96px minmax(0, 1fr);",
        "justify-items: start;",
        "text-align: left;",
        "grid-template-rows: auto minmax(0, 1fr);",
        '.browser-gallery[data-view="list"] .browser-media-prompt-heading {',
        "align-items: flex-start;",
        "min-height: 72px;",
        '.browser-gallery[data-view="list"] .browser-media-prompt-label::after {',
        '.browser-gallery[data-view="list"] .browser-media-source-actions {',
        "grid-column: 2;",
        "grid-row: 3;",
        "justify-self: end;",
        "align-self: end;",
        '.browser-gallery[data-view="list"] .browser-media-remove {',
        "left: 12px;",
        '.browser-gallery[data-view="list"] .browser-media-remove-label {',
        "text-overflow: ellipsis;",
    )

    for token in expected_tokens:
        assert token in stylesheet


def _css_rule(stylesheet: str, selector: str) -> str:
    """Return the declarations of the first rule that starts with the exact selector text."""
    start = stylesheet.index(selector)
    return stylesheet[start:stylesheet.index("\n}", start)]


def test_chatgpt_media_sessions_index_shows_uncropped_covers_in_grid_and_list() -> None:
    """Keep every Sessions cover complete at the full cover width in both layouts."""
    stylesheet = _stylesheet()

    for token in (
        ".browser-session-card {",
        ".browser-session-card:has(.browser-session-open:focus-visible) {",
        ".browser-session-card-title {",
        "-webkit-line-clamp: 2;",
        '.browser-session-gallery[data-view="list"] .browser-session-open {',
        "grid-template-columns: 112px minmax(0, 1fr);",
        '.browser-session-gallery[data-view="list"] .browser-session-card-meta {',
        "justify-content: flex-end;",
        '.browser-session-gallery[data-view="list"] .browser-session-card-time::before {',
        '.browser-session-gallery[data-view="grid"] {',
        "grid-template-columns: repeat(2, minmax(0, 1fr));",
        "grid-template-columns: 88px minmax(0, 1fr);",
    ):
        assert token in stylesheet

    cover_rule = _css_rule(stylesheet, ".browser-session-cover {")
    media_rule = _css_rule(stylesheet, ".browser-session-cover-media {")
    list_cover_rule = _css_rule(stylesheet, '.browser-session-gallery[data-view="list"] .browser-session-cover {')
    # The grid cover grows to the row's tallest image and centers shorter ones.
    for declaration in ("display: grid;", "flex: 1 1 auto;", "place-items: center;", "overflow: hidden;"):
        assert declaration in cover_rule
    for declaration in ("width: 100%;", "height: auto;", "object-fit: contain;"):
        assert declaration in media_rule
    # No fixed frame or crop may return: the image box always follows the image's own ratio.
    for rule in (cover_rule, media_rule, list_cover_rule):
        assert "aspect-ratio" not in rule
        assert "object-fit: cover" not in rule
        assert "position: absolute" not in rule
    assert "--browser-session-cover-fit" not in stylesheet
    # A status-pill minimum applies only while no catalog size reserves the image box.
    assert (
        ".browser-session-cover:not(.is-ready):has(> .browser-session-cover-media:not([height])),\n"
        ".browser-session-cover.is-load-failed {\n    min-height: 96px;"
    ) in stylesheet
    # The media gallery's list rules give .browser-preview a 280px minimum height; the covers
    # keep their own classes so those rules cannot stretch them.
    assert ".browser-session-cover .browser-preview-media" not in stylesheet
    assert "min-height: 280px" not in cover_rule + media_rule + list_cover_rule


def test_local_resources_sidebar_filter_menus_have_an_opaque_base() -> None:
    """Keep sidebar filter menus opaque over the next field without changing the shared default."""
    stylesheet = _stylesheet()

    override = _css_rule(stylesheet, ".browser-filter-form .browser-filter-select {")
    assert override.strip().endswith(
        "--shared-select-dropdown-material: var(--frosted-glass-opaque-background);"
    )
    # The override follows the shell rule it adapts.
    assert stylesheet.index(".browser-filter-select {") < stylesheet.index(
        ".browser-filter-form .browser-filter-select {"
    )
    # Every other standard select keeps the approved translucent Period material.
    assert "--shared-select-dropdown-surface-opacity: 62%;" in stylesheet
    assert "background: var(--shared-select-dropdown-material);" in _css_rule(
        stylesheet, ".trade-strategy-dropdown {"
    )


def test_browser_cached_media_previews_preserve_full_image_ratio() -> None:
    """Keep cached image previews complete instead of forcing a crop box."""
    stylesheet = _stylesheet()
    preview_start = stylesheet.index(".browser-media-preview {")
    preview_rule = stylesheet[preview_start:stylesheet.index("\n}", preview_start)]
    media_start = stylesheet.index(".browser-media-preview img,\n.browser-media-preview video {")
    media_rule = stylesheet[media_start:stylesheet.index("\n}", media_start)]

    for token in ("height: auto;", "align-self: flex-start;"):
        assert token in preview_rule

    for token in (
        "height: auto;",
        "max-height: none;",
        "object-fit: contain;",
        "object-position: center;",
    ):
        assert token in media_rule

    assert "aspect-ratio: 4 / 3;" not in preview_rule
    assert "object-fit: cover;" not in media_rule


def test_browser_filters_omit_page_reset_and_refresh_actions() -> None:
    """Keep Local resources focused on filters that change the current view."""
    stylesheet = _stylesheet()
    for token in (
        "--control-compact-height: 28px;",
        "--control-form-height: 36px;",
    ):
        assert token in stylesheet

    compact_start = stylesheet.index(".ghost-link--compact {")
    compact_rule = stylesheet[compact_start:stylesheet.index("\n}", compact_start)]
    select_start = stylesheet.index(".trade-strategy-select,\n.form-select {")
    select_rule = stylesheet[select_start:stylesheet.index("\n}", select_start)]
    source_start = stylesheet.index(".trade-strategy-select.browser-source-filter-trigger {")
    source_rule = stylesheet[source_start:stylesheet.index("\n}", source_start)]
    status_start = stylesheet.index(".status-chip,\n.ghost-link {")
    status_rule = stylesheet[status_start:stylesheet.index("\n}", status_start)]
    ghost_start = stylesheet.index(".ghost-link {\n    background:")
    ghost_rule = stylesheet[ghost_start:stylesheet.index("\n}", ghost_start)]
    icon_start = stylesheet.index(".browser-source-filter-trigger .browser-picker-selected-icon-shell {")
    icon_rule = stylesheet[icon_start:stylesheet.index("\n}", icon_start)]

    assert "min-height: var(--control-compact-height);" in compact_rule
    assert "height: var(--control-compact-height);" in compact_rule
    assert "padding-inline: 4px;" in compact_rule
    assert "font-size: var(--font-size-3);" in compact_rule
    assert "line-height: 1;" in compact_rule
    assert "min-height: var(--control-form-height);" in select_rule
    assert "min-height: var(--control-form-height);" in source_rule
    assert "min-height: var(--control-compact-height);" in status_rule
    assert "font-weight: var(--font-weight-medium);" in ghost_rule
    assert "font-weight: var(--font-weight-semibold);" not in ghost_rule
    assert "font-weight:" not in compact_rule
    assert "width: 18px;" in icon_rule
    assert "height: 18px;" in icon_rule

    browser_template = (
        STYLE_PATH.parents[1] / "templates/browser.html"
    ).read_text(encoding="utf-8")
    assert ".browser-filter-actions" not in stylesheet
    assert ".browser-clear-link" not in stylesheet
    assert 'class="secondary-button browser-session-back-link"' in browser_template
    assert 'class="ghost-link ghost-link--compact browser-session-back-link"' not in browser_template
    assert "ChatGPT Media cache" not in browser_template
    assert "browser-chatgpt-media-link" not in browser_template
    for removed_markup in (
        "browser-filter-actions",
        "browser-clear-link",
        "browser-refresh-button",
        ">Clear filters<",
        ">Refresh cache<",
    ):
        assert removed_markup not in browser_template


def test_style_token_secondary_button_preview_stays_intrinsic_and_reserves_svg_icon() -> None:
    """Keep the Style tokens specimen compact while leaving icon use data-driven."""
    stylesheet = _stylesheet()
    preview_start = stylesheet.index(".style-token-secondary-button-preview {")
    preview_rule = stylesheet[preview_start:stylesheet.index("\n}", preview_start)]
    button_start = stylesheet.index(".style-token-secondary-button-demo .secondary-button {")
    button_rule = stylesheet[button_start:stylesheet.index("\n}", button_start)]
    secondary_start = stylesheet.index(".secondary-button {")
    secondary_rule = stylesheet[secondary_start:stylesheet.index("\n}", secondary_start)]

    assert "gap: 6px;" in button_rule
    for token in ("width: fit-content;", "max-width: 100%;"):
        assert token in preview_rule
        assert token in button_rule
        assert token in secondary_rule
    assert "justify-self: end;" in secondary_rule
    assert "margin-inline-start: auto;" in secondary_rule
    assert "\n    width: auto;" not in secondary_rule
    assert "\n    width: 100%;" not in secondary_rule

    template = (
        STYLE_PATH.parents[1] / "templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    assert "row.use_icon" in template
    assert "row.icon_class" in template
    assert "data-style-token-secondary-button-use-icon" in template


def test_prompt_tag_specimen_reuses_the_saved_prompt_tag_contract() -> None:
    """Keep the Style tokens tag specimen on the live prompt-tag classes."""
    stylesheet = _stylesheet()
    prompt_tag_start = stylesheet.index("\n.browser-prompt-tag {") + 1
    prompt_tag_rule = stylesheet[prompt_tag_start:stylesheet.index("\n}", prompt_tag_start)]

    for token in (
        "border-radius: var(--radius-pill);",
        "color: var(--accent-text);",
        "font-size: var(--font-ui-sm);",
        "font-weight: var(--font-weight-medium);",
    ):
        assert token in prompt_tag_rule

    template = (
        STYLE_PATH.parents[1] / "templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    assert 'data-style-token-demo="prompt-tag"' in template
    assert 'class="browser-prompt-tag"' in template
    assert 'class="browser-prompt-tag-remove"' in template
    assert 'data-style-token-demo="type-specimen"' not in template
    assert 'aria-label="Frosted glass demo"' in template
    assert "The Agent selector keeps the active browser visible" not in template

    cache_template = (
        STYLE_PATH.parents[1] / "templates/_cache_page.html"
    ).read_text(encoding="utf-8")
    assert 'class="secondary-button cache-settings-link"' in cache_template
    secondary_start = stylesheet.index(".secondary-button {")
    secondary_rule = stylesheet[secondary_start:stylesheet.index("\n}", secondary_start)]
    for token in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "text-decoration: none;",
        "width: fit-content;",
        "max-width: 100%;",
        "justify-self: end;",
    ):
        assert token in secondary_rule


def test_style_token_component_catalog_consumes_the_sibling_control_contracts() -> None:
    """Keep shared Primary, Switch, material, and physical-layout primitives live."""
    stylesheet = _stylesheet()

    primary_start = stylesheet.index(".primary-button {")
    primary_rule = stylesheet[primary_start:stylesheet.index("\n}", primary_start)]
    for token in (
        "min-height: var(--primary-button-min-height);",
        "padding: var(--primary-button-pad-block) var(--primary-button-pad-inline);",
        "border: var(--primary-button-border);",
        "background: var(--primary-button-background);",
        "font-weight: var(--primary-button-font-weight);",
    ):
        assert token in primary_rule

    switch_start = stylesheet.index(".ios-switch-slider {")
    switch_rule = stylesheet[switch_start:stylesheet.index("\n}", switch_start)]
    assert "border-radius: var(--switch-radius);" in switch_rule
    assert "background: var(--switch-track-background);" in switch_rule
    assert "box-shadow: var(--switch-track-shadow);" in switch_rule

    for token in (
        "--segmented-control-material: var(--frosted-glass-background);",
        "--circular-icon-button-material: var(--frosted-glass-background);",
        "--settings-round-icon-button-material: var(--circular-icon-button-material);",
        "--settings-action-package-material: var(--frosted-glass-background);",
        "--workspace-modal-material: var(--frosted-glass-notice-background);",
        "--notice-floating-material: var(--frosted-glass-notice-background);",
        "--scrollable-data-table-header-material: var(--frosted-glass-background);",
        "--shared-select-trigger-material: var(--frosted-glass-background);",
        "--shared-select-trigger-material-hover: var(--frosted-glass-background-hover);",
        "--shared-select-dropdown-surface-opacity: 62%;",
        "--shared-select-border: var(--frosted-glass-border);",
        "--shared-select-shadow: var(--frosted-glass-shadow);",
        "--shared-select-shadow-hover: var(--frosted-glass-shadow-hover);",
        "--shared-select-blur: blur(12px);",
    ):
        assert token in stylesheet

    for fragment in (
        ".style-token-card {",
        "grid-template-columns: minmax(220px, var(--style-token-demo-width-effective)) minmax(280px, 1fr);",
        ".style-token-demo-surface {",
        "overflow: visible;",
        "@media (max-width: 900px) {",
        ".style-token-card { grid-template-columns: minmax(0, 1fr); }",
    ):
        assert fragment in stylesheet


def test_floating_notice_material_cannot_rejoin_the_generic_dock_shader() -> None:
    """Keep late surface overrides on the approved notification variant."""
    stylesheet = _stylesheet()
    assert ".notice-floating,\n.sidebar-dock {" not in stylesheet
    rules = re.findall(r"(?m)^\.notice-floating \{([^}]+)\}", stylesheet)
    assert len(rules) >= 2
    for rule in rules:
        for declaration in (
            "background: var(--notice-floating-material);",
            "border: var(--frosted-glass-notice-border);",
            "box-shadow: var(--frosted-glass-notice-shadow);",
            "backdrop-filter: var(--frosted-glass-notice-blur);",
            "-webkit-backdrop-filter: var(--frosted-glass-notice-blur);",
        ):
            assert declaration in rule


def test_strategy_tuning_catalog_uses_the_shared_button_panel_contract() -> None:
    """Keep the optional tuning action and its panel synchronized with Worthward."""
    stylesheet = _stylesheet()
    template = (
        STYLE_PATH.parents[1] / "templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    controller = (
        STYLE_PATH.parent / "settings-style-tokens.js"
    ).read_text(encoding="utf-8")

    for token in (
        "--strategy-tune-button-size: var(--shared-select-control-height);",
        "--strategy-tune-button-icon-size: 14px;",
        "--strategy-tune-panel-gap: 4px;",
        "--strategy-tune-panel-padding: 10px;",
        "--strategy-tune-panel-row-gap: 10px;",
        "--strategy-tune-panel-row-height: 35px;",
        "--strategy-tune-panel-label-share: 65%;",
    ):
        assert token in stylesheet
    for selector in (
        ".trade-strategy-tune-button {",
        ".trade-strategy-params-popover {",
        ".style-token-strategy-tuning-demo {",
    ):
        assert selector in stylesheet
    for marker in (
        'row.sample_kind == "strategy-tuning-control"',
        "data-style-token-strategy-tune-button",
        "data-style-token-strategy-tuning-panel",
        'aria-label="Tune strategy parameters"',
        ">Strategy parameters</span>",
    ):
        assert marker in template
    assert "bindStyleTokenStrategyTuningDemo" in controller
    assert 'panel.hidden = !open;' in controller


def test_style_token_refresh_preview_uses_the_13px_annotation_size() -> None:
    """Keep the catalog-only refresh specimen on the shared text-size token."""
    stylesheet = _stylesheet()
    template = (
        STYLE_PATH.parents[1] / "templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    compact_start = stylesheet.index(".ghost-link--compact {")
    compact_rule = stylesheet[compact_start:stylesheet.index("\n}", compact_start)]
    refresh_start = stylesheet.index(".browser-refresh-button {")
    refresh_rule = stylesheet[refresh_start:stylesheet.index("\n}", refresh_start)]

    assert "font-size: var(--font-size-3);" in compact_rule
    assert "font-size: var(--font-size-3);" in refresh_rule
    assert 'data-style-token-secondary-button' in template


def test_browser_filter_select_uses_one_shared_frosted_surface() -> None:
    """Keep Local resources and Agent menus on one shared surface; only the base material varies."""
    stylesheet = _stylesheet()
    dropdown_start = stylesheet.index(".trade-strategy-dropdown {")
    dropdown_rule = stylesheet[dropdown_start:stylesheet.index("\n}", dropdown_start)]
    select_shell_start = stylesheet.index(".browser-filter-select {")
    select_shell_rule = stylesheet[select_shell_start:stylesheet.index("\n}", select_shell_start)]
    open_rule_start = stylesheet.index(".browser-filter-select.is-open .browser-filter-select-dropdown {")
    open_rule = stylesheet[open_rule_start:stylesheet.index("\n}", open_rule_start)]

    for token in (
        "border-radius: var(--shared-select-dropdown-radius);",
        "background: var(--shared-select-dropdown-material);",
        "box-shadow: var(--shared-select-shadow);",
        "backdrop-filter: var(--shared-select-blur);",
        "-webkit-backdrop-filter: var(--shared-select-blur);",
        "border: var(--shared-select-border);",
        "background-clip: padding-box;",
        "max-height: var(--shared-select-dropdown-max-height);",
    ):
        assert token in dropdown_rule
    agent_dropdown_start = stylesheet.index(
        ".backtest-shared-select-dropdown.browser-session-dropdown {"
    )
    agent_dropdown_rule = stylesheet[
        agent_dropdown_start:stylesheet.index("\n}", agent_dropdown_start)
    ]
    assert agent_dropdown_rule == (
        ".backtest-shared-select-dropdown.browser-session-dropdown {\n"
        "    z-index: var(--layer-global-popover);\n"
        "    display: none;"
    )
    assert ".backtest-shared-select-dropdown.browser-session-dropdown::before" not in stylesheet
    assert "position: relative;" in select_shell_rule
    assert "z-index: var(--layer-global-popover);" in stylesheet
    assert "display: grid;" in open_rule
    settings_host_start = stylesheet.index(
        "#settings_workspace .workspace-article-card:has(> [data-settings-content-scrollport]) {"
    )
    settings_host = stylesheet[
        settings_host_start:stylesheet.index("\n}", settings_host_start)
    ]
    assert "backdrop-filter: none;" in settings_host
    assert "-webkit-backdrop-filter: none;" in settings_host
    assert "background:" not in settings_host
    assert "border:" not in settings_host
    assert "box-shadow:" not in settings_host
    assert (
        ".style-token-demo:has(.browser-filter-select.is-open),\n"
        ".style-token-demo:has(.agent-combobox.is-agent-combobox-open) {\n"
        "    z-index: var(--layer-global-popover);"
        in stylesheet
    )
    material = re.search(
        r"--shared-select-dropdown-material:\s*(.*?);", stylesheet, re.DOTALL,
    ).group(1)
    assert "var(--frosted-glass-background)" not in material
    assert "var(--frosted-glass-opaque-background)" not in material
    for fragment in (
        "var(--theme-glass-highlight) 56%, transparent",
        "var(--theme-glass-highlight) 16%, transparent",
        "var(--theme-background) var(--shared-select-dropdown-surface-opacity), transparent",
    ):
        assert fragment in material
    assert (
        '.browser-filter-select[data-shared-select-kind="agent-operating-system"] {'
        not in stylesheet
    )


def test_shared_select_reuses_regular_labels_pill_options_and_browser_height() -> None:
    """Keep the annotated select values on their shared production rules."""
    stylesheet = _stylesheet()
    label_start = stylesheet.index(
        ".trade-strategy-trigger-label.browser-session-trigger-label {"
    )
    label_rule = stylesheet[label_start:stylesheet.index("\n}", label_start)]
    option_start = stylesheet.index(".trade-strategy-dropdown-option {")
    option_rule = stylesheet[option_start:stylesheet.index("\n}", option_start)]
    source_option_start = stylesheet.index(".browser-source-filter-option {")
    source_option_rule = stylesheet[
        source_option_start:stylesheet.index("\n}", source_option_start)
    ]
    agent_browser_start = stylesheet.index(
        ".agent-browser-combobox .agent-combobox-trigger {"
    )
    agent_browser_rule = stylesheet[
        agent_browser_start:stylesheet.index("\n}", agent_browser_start)
    ]
    text_input_start = stylesheet.index(".shared-select-text-input {")
    text_input_rule = stylesheet[
        text_input_start:stylesheet.index("\n}", text_input_start)
    ]
    trigger_start = stylesheet.index(".browser-filter-select-trigger {")
    trigger_rule = stylesheet[trigger_start:stylesheet.index("\n}", trigger_start)]

    assert "font-weight: var(--font-weight-regular);" in label_rule
    assert "border-radius: var(--shared-select-option-radius);" in option_rule
    assert "min-height: var(--shared-select-option-min-height);" in option_rule
    assert "grid-template-columns: 16px minmax(0, 1fr);" in option_rule
    assert "grid-template-columns: 16px 22px minmax(0, 1fr);" in source_option_rule
    assert "--shared-select-option-min-height: 36px;" in stylesheet
    assert "min-height: var(--control-form-height);" in agent_browser_rule
    assert "padding-block: 3px;" in agent_browser_rule
    for declaration in (
        "height: var(--shared-select-control-height);",
        "min-height: var(--shared-select-control-height);",
        "padding: 0 var(--shared-select-trigger-padding-inline-end) 0 10px;",
        "border: var(--shared-select-border);",
        "border-radius: var(--radius-pill);",
        "background: var(--shared-select-trigger-material);",
        "box-shadow: var(--shared-select-shadow);",
        "backdrop-filter: var(--shared-select-blur);",
    ):
        assert declaration in trigger_rule
    for declaration in (
        "height: var(--shared-select-control-height);",
        "min-height: var(--shared-select-control-height);",
        "border: var(--frosted-glass-border);",
        "border-radius: var(--radius-control);",
        "background: var(--shared-select-trigger-material);",
        "box-shadow: var(--frosted-glass-shadow);",
    ):
        assert declaration in text_input_rule


def test_browser_grid_filename_wraps_without_hiding_its_extension() -> None:
    """Allow grid filenames to wrap fully while keeping list rows compact."""
    stylesheet = _stylesheet()
    title_start = stylesheet.index(".browser-media-card-title {")
    title_rule = stylesheet[title_start:stylesheet.index("\n}", title_start)]
    list_title_start = stylesheet.index(
        '.browser-gallery[data-view="list"] .browser-media-card-title {'
    )
    list_title_rule = stylesheet[
        list_title_start:stylesheet.index("\n}", list_title_start)
    ]

    assert "display: block;" in title_rule
    assert "overflow-wrap: anywhere;" in title_rule
    assert "word-break: break-word;" in title_rule
    assert "-webkit-line-clamp" not in title_rule
    assert "display: block;" in list_title_rule
    assert "white-space: nowrap;" in list_title_rule


def test_chatgpt_session_metrics_put_the_session_name_on_its_own_row() -> None:
    """Keep session metrics capped while the session name retains its own row."""
    stylesheet = _stylesheet()

    for token in (
        ".browser-metric-grid.browser-session-metric-grid {",
        "grid-template-columns: repeat(2, minmax(0, 1fr));",
        ".browser-session-name-metric {",
        "grid-column: 1 / -1;",
        ".browser-session-controls-row {",
        "justify-content: flex-end;",
    ):
        assert token in stylesheet

    card_start = stylesheet.index(
        ".browser-metric-grid.browser-session-metric-grid > .metric-card {"
    )
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    assert "width: 100%;" in card_rule
    assert "max-width: var(--layout-control-width);" in card_rule

    session_name_start = stylesheet.index(".browser-metric-grid .browser-session-name-metric strong {")
    session_name_rule = stylesheet[session_name_start:stylesheet.index("\n}", session_name_start)]
    assert "overflow-wrap: anywhere;" in session_name_rule


def test_browser_metric_foundation_and_prompt_copy_use_shared_sizes() -> None:
    """Keep browser metrics on Foundation and inline prompt copy on the shared type scale."""
    stylesheet = _stylesheet()

    browser_template = (
        STYLE_PATH.parents[1] / "templates/browser.html"
    ).read_text(encoding="utf-8")
    assert "foundation-metric-card" in browser_template
    assert "browser-media-primary-metric" not in browser_template
    assert ".browser-media-primary-metric strong {" not in stylesheet
    prompt_start = stylesheet.index(".browser-media-prompt-preview {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]

    assert "font-size: var(--font-ui-sm);" in prompt_rule


def test_browser_media_preview_kind_uses_regular_weight() -> None:
    """Keep Image and Video preview labels on the regular UI weight."""
    stylesheet = _stylesheet()
    kind_start = stylesheet.index(".browser-preview-kind {")
    kind_rule = stylesheet[kind_start:stylesheet.index("\n}", kind_start)]

    assert "font-weight: var(--font-weight-regular);" in kind_rule


def test_browser_pagination_matches_the_sibling_floating_control_states() -> None:
    """Keep unselected browser pagination controls visually transparent by default."""
    stylesheet = _stylesheet()
    button_start = stylesheet.index(".browser-pagination .local-store-page-button {")
    button_rule = stylesheet[button_start:stylesheet.index("\n}", button_start)]
    hover_start = stylesheet.index(
        ".browser-pagination .local-store-page-button:not(.is-active):not(.local-store-page-placeholder):hover,"
    )
    hover_rule = stylesheet[hover_start:stylesheet.index("\n}", hover_start)]

    for token in (
        "border-radius: 50%;",
        "border-color: transparent;",
        "background: transparent;",
        "box-shadow: none;",
        "backdrop-filter: none;",
            "color: var(--local-store-pagination-button-color);",
    ):
        assert token in button_rule

    assert "border: var(--frosted-glass-border);" in hover_rule
    assert "transform:" not in hover_rule

    ellipsis_start = stylesheet.index(".browser-pagination .local-store-page-ellipsis {")
    ellipsis_rule = stylesheet[ellipsis_start:stylesheet.index("\n}", ellipsis_start)]
    ellipsis_hover_start = stylesheet.index(
        ".browser-pagination .local-store-page-ellipsis:is(:hover, :focus-within) {"
    )
    ellipsis_hover_rule = stylesheet[ellipsis_hover_start:stylesheet.index("\n}", ellipsis_hover_start)]
    assert "border-radius: var(--radius-pill);" in ellipsis_rule
    assert "transition:" in ellipsis_rule
    assert "background: var(--frosted-glass-background-hover);" in ellipsis_hover_rule
    assert "box-shadow: var(--frosted-glass-shadow-active);" in ellipsis_hover_rule


def test_motion_tokens_match_the_shared_spring_contract() -> None:
    """Resolve finite motion through the shared damping-ratio 0.80 spring."""
    stylesheet = _stylesheet()

    for token in (
        "--motion-duration-fast: 160ms;",
        "--motion-duration-standard: 240ms;",
        "--motion-duration-emphasized: 420ms;",
        "--motion-duration-spatial: 560ms;",
        "--motion-spring-080: linear(0, .02939, .10213, .19948",
        "--motion-standard: var(--motion-spring-080);",
        "--motion-emphasized: var(--motion-spring-080);",
        "--motion-inertial: var(--motion-spring-080);",
        "--motion-bouncy: var(--motion-spring-080);",
        "--motion-overshoot: var(--motion-spring-080);",
    ):
        assert token in stylesheet
    assert "cubic-bezier(" not in stylesheet


def test_agent_response_pagination_ellipsis_has_a_visible_hover_affordance() -> None:
    """Keep the Agent response ellipsis visibly interactive on hover."""
    stylesheet = _stylesheet()

    for token in (
        ".browser-pagination.agent-response-pagination .local-store-page-ellipsis:hover,",
        "cursor: pointer;",
        "background: var(--frosted-glass-background-hover);",
        "color: var(--accent-text-hover);",
        ".browser-pagination.agent-response-pagination .local-store-page-ellipsis-dots {",
        "transform: scale(1.12);",
    ):
        assert token in stylesheet


def test_browser_pagination_indicator_uses_composited_spatial_motion() -> None:
    """Keep pagination indicator movement smooth when page controls are rebuilt."""
    stylesheet = _stylesheet()
    indicator_start = stylesheet.index(".browser-pagination .local-store-pagination-indicator {")
    indicator_rule = stylesheet[indicator_start:stylesheet.index("\n}", indicator_start)]

    for token in (
        "transform: translate3d(0, 0, 0) scale(1);",
        "transition:",
        "transform var(--local-store-pagination-motion-duration) var(--local-store-pagination-motion-easing),",
        "opacity var(--motion-duration-standard) var(--motion-standard);",
        "will-change: transform, opacity;",
    ):
        assert token in indicator_rule


def test_browser_pagination_range_menu_uses_glass_and_gel_motion_tokens() -> None:
    """Keep range expansion aligned with the sibling popover motion language."""
    stylesheet = _stylesheet()

    menu = stylesheet.split(".browser-pagination-range-menu {", 1)[1].split("}", 1)[0]
    assert "background: var(--frosted-glass-background);" in menu
    assert "backdrop-filter: var(--frosted-glass-blur);" in menu
    assert "opaque-background" not in menu
    for token in (
        ".browser-pagination-range-menu {",
        "background-clip: padding-box;",
        "backdrop-filter: var(--frosted-glass-blur);",
        "overflow-y: auto;",
        "scrollbar-width: none;",
        ".browser-pagination-range-menu.is-scrollable {",
        "overflow-y: auto;",
        "border-radius: var(--radius-soft);",
        "animation: browser-pagination-range-gel-in 300ms var(--motion-bouncy) both;",
        "@keyframes browser-pagination-range-gel-in {",
        "grid-template-columns: repeat(auto-fill, minmax(72px, 1fr));",
    ):
        assert token in stylesheet


def test_browser_pagination_range_menu_hides_the_scrollbar_track() -> None:
    """Keep the range menu scrollable without painting a scrollbar track."""
    stylesheet = _stylesheet()
    menu_start = stylesheet.index(".browser-pagination-range-menu {")
    menu_end = stylesheet.index(".browser-pagination-range-menu.is-scrollable {", menu_start)
    menu_rule = stylesheet[menu_start:menu_end]

    assert "overflow-y: auto;" in menu_rule
    assert "scrollbar-width: none;" in menu_rule
    assert "-ms-overflow-style: none;" in menu_rule
    assert "border-radius: var(--radius-soft);" in menu_rule
    assert "scrollbar-gutter:" not in menu_rule
    scrollbar_start = stylesheet.index(".browser-pagination-range-menu::-webkit-scrollbar {")
    scrollbar_rule = stylesheet[scrollbar_start:stylesheet.index("\n}", scrollbar_start)]
    assert "width: 0;" in scrollbar_rule
    assert "height: 0;" in scrollbar_rule
    assert "background: transparent;" in scrollbar_rule
    track_start = stylesheet.index(".browser-pagination-range-menu::-webkit-scrollbar-track {")
    track_rule = stylesheet[track_start:stylesheet.index("\n}", track_start)]
    assert "background: transparent;" in track_rule


def test_browser_pagination_range_menu_respects_clipping_ancestors() -> None:
    """Keep the range menu inside the nearest scrollable workspace boundary."""
    script = (
        Path(__file__).resolve().parents[1] / "app/web/static/local-media-browser.js"
    ).read_text(encoding="utf-8")

    for token in (
        "function paginationRangeMenuClipBounds(picker)",
        "style.overflowX !== \"visible\" || style.overflowY !== \"visible\"",
        "const clipTop = Math.max(viewportInset, clipBounds.top);",
        "const clipBottom = Math.min(window.innerHeight - viewportInset, clipBounds.bottom);",
        "const spaceAbove = Math.max(0, pickerRect.top - clipTop - menuGap);",
        "const spaceBelow = Math.max(0, clipBottom - pickerRect.bottom - menuGap);",
    ):
        assert token in script


def test_segmented_control_uses_the_sibling_generic_pill_contract() -> None:
    """Keep Cache content modes on the sibling project's generic control contract."""
    stylesheet = _stylesheet()
    option_start = stylesheet.index(".segmented-control-option span {")
    option_rule = stylesheet[option_start:stylesheet.index("\n}", option_start)]
    selected_start = stylesheet.index(".segmented-control-option input:checked + span,")
    selected_rule = stylesheet[selected_start:stylesheet.index("\n}", selected_start)]
    control_start = stylesheet.index(".segmented-control,\n.range-mode-shell {")
    control_rule = stylesheet[control_start:stylesheet.index("\n}", control_start)]
    browser_start = stylesheet.index(".browser-content-mode-control {")
    browser_rule = stylesheet[browser_start:stylesheet.index("\n}", browser_start)]
    style_token_start = stylesheet.index(".style-token-page .range-mode-shell {")
    style_token_rule = stylesheet[style_token_start:stylesheet.index("\n}", style_token_start)]

    for token in (
        ".segmented-control,\n.range-mode-shell {",
        "--segmented-option-count: 2;",
        "grid-template-columns: repeat(var(--segmented-option-count), minmax(0, 1fr));",
        "--mode-switch-radius: var(--radius-pill);",
        "--mode-switch-gap: 4px;",
        "--mode-switch-label-color: var(--theme-muted);",
        "--mode-switch-label-color-active: var(--accent-contrast);",
        "border: 0;",
        ".segmented-control[data-option-count]::before,\n.range-mode-shell[data-option-count]::before {",
        "transform: translateX(calc((100% + var(--mode-switch-gap)) * var(--segmented-active-index, 0)));",
        ".segmented-control[data-segmented-pill=\"measured\"][data-option-count]::before,",
        "transform: translateX(var(--segmented-pill-left, calc((100% + var(--mode-switch-gap)) * var(--segmented-active-index, 0))));",
        ".segmented-control-option,\n.range-mode-option {",
        "text-decoration: none;",
        ".segmented-control-option input:checked + span,",
        "font-weight: var(--font-weight-regular);",
        "font-weight: var(--font-weight-bold);",
        "color: var(--mode-switch-label-color-active);",
        ".browser-chat-list {",
        ".browser-chat-message {",
        ".browser-chat-message-link {",
        ".chart-panel.workspace.browser-workspace {",
        ".browser-text-summary-card {",
        "height: auto;",
        ".browser-session-table-number {",
        "text-align: center;",
        ".browser-chat-role-mark {",
        ".browser-session-table-role {",
        "display: table-cell;",
        ".browser-session-detail-actions {",
        ".browser-session-neighbor-nav {",
        ".browser-session-neighbor-button:disabled {",
        ".browser-session-neighbor-prev-icon {",
        ".browser-session-neighbor-next-icon {",
        ".browser-session-actions {",
        ".browser-session-action-button {",
        ".browser-session-actions > .browser-session-open-original-button {",
        ".browser-session-actions > .browser-session-refresh-button {",
        ".browser-session-actions > .browser-session-full-export-button {",
        ".browser-session-table-message figure {",
        ".browser-session-table-message figcaption {",
        "margin-inline: 0;",
        ".browser-session-drawer-refresh-icon {",
        'mask-image: url("/static/images/arrow.trianglehead.clockwise.svg");',
        ".browser-session-page-export-icon {",
        ".browser-session-export-icon {",
        ".browser-session-index-table .browser-session-col-number {",
        ".browser-session-table-source {",
        ".browser-session-source-mark,",
        ".browser-session-table-role > .browser-chat-role-mark,",
        "display: grid;",
        "margin-inline: auto;",
        ".browser-session-table-updated-link {",
    ):
        assert token in stylesheet

    assert "font-weight: var(--font-weight-regular);" in option_rule
    assert "font-weight: var(--font-weight-bold);" not in option_rule
    assert "font-weight: var(--font-weight-bold);" in selected_rule
    for token in (
        "background: var(--frosted-glass-background);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
    ):
        assert token in control_rule
    assert "white-space: nowrap;" in option_rule
    assert "overflow-wrap: normal;" in option_rule
    assert "box-shadow:" not in style_token_rule
    for token in (
        '.segmented-control-option:has(input:disabled) > span,',
        '.segmented-control-option[aria-disabled="true"] > span,',
        "opacity: 0.55;",
        '.segmented-control[data-segmented-overflow="1"]',
        "var(--mode-switch-thumb-shadow-start-edge)",
        "var(--mode-switch-thumb-shadow-end-edge)",
    ):
        assert token in stylesheet
    for token in ("width: fit-content;", "max-width: 100%;", "margin-inline: auto;"):
        assert token in control_rule
    for token in ("width: fit-content;", "max-width: 100%;", "justify-self: center;"):
        assert token in browser_rule
        assert token in style_token_rule


def test_browser_session_safari_drawer_icon_inherits_the_action_color() -> None:
    """Keep the session drawer's Safari mark legible in every action state."""
    stylesheet = _stylesheet()
    icon_start = stylesheet.index(".browser-session-action-button .browser-session-safari-icon {")
    icon_rule = stylesheet[icon_start:stylesheet.index("\n}", icon_start)]

    for token in (
        "background: currentColor;",
        'mask: url("/static/images/safari.svg") center/contain no-repeat;',
        '-webkit-mask: url("/static/images/safari.svg") center/contain no-repeat;',
    ):
        assert token in icon_rule


def test_style_tokens_sidebar_matches_the_canonical_worthward_icon_rail() -> None:
    """Keep the Settings icon rail surface-free and active-blue."""
    stylesheet = _stylesheet()
    category_icon_start = stylesheet.index(".settings-category-nav-icon {")
    category_icon_rule = stylesheet[
        category_icon_start:stylesheet.index("\n}", category_icon_start)
    ]
    settings_icon_start = stylesheet.index(".settings-nav-item .icon,")
    settings_icon_rule = stylesheet[
        settings_icon_start:stylesheet.index("\n}", settings_icon_start)
    ]
    style_token_start = stylesheet.index(".settings-category-nav-item-style-tokens {")
    style_token_rule = stylesheet[
        style_token_start:stylesheet.index("\n}", style_token_start)
    ]
    settings_style_token_start = stylesheet.index(".settings-nav-item-style-tokens {")
    settings_style_token_rule = stylesheet[
        settings_style_token_start:stylesheet.index("\n}", settings_style_token_start)
    ]
    active_rule_start = stylesheet.index(".settings-nav-item.is-active .icon {")
    active_rule = stylesheet[
        active_rule_start:stylesheet.index("\n}", active_rule_start)
    ]

    assert "background: var(--settings-icon-background, var(--settings-category-icon-tint, var(--theme-muted)));" in category_icon_rule
    assert "background: var(--settings-icon-background, var(--settings-icon-tint, var(--theme-muted)));" in settings_icon_rule
    assert "background: var(--settings-icon-background, var(--accent-fill));" in active_rule
    assert '--settings-category-icon-url: url("/static/images/wand.and.sparkles.inverse.svg");' in style_token_rule
    assert "--settings-icon-background:" not in style_token_rule
    assert "--settings-icon-background: linear-gradient" in settings_style_token_rule

    nav_start = stylesheet.index(".settings-category-nav {")
    nav_rule = stylesheet[nav_start:stylesheet.index("\n}", nav_start)]
    shell_start = stylesheet.index(".settings-category-nav-icon-shell {")
    shell_rule = stylesheet[shell_start:stylesheet.index("\n}", shell_start)]
    sidebar_start = stylesheet.index(".style-token-page .panel.sidebar {")
    sidebar_rule = stylesheet[sidebar_start:stylesheet.index("\n}", sidebar_start)]
    assert "margin: 0;" in nav_rule
    assert "border-radius: 0;" in shell_rule
    assert "background: transparent;" in shell_rule
    assert "box-shadow: none;" in shell_rule
    for declaration in (
        "border: var(--sidebar-shell-border);",
        "border-radius: var(--sidebar-shell-radius);",
        "background: var(--sidebar-shell-background);",
        "box-shadow: var(--sidebar-shell-shadow);",
        "backdrop-filter: var(--sidebar-shell-blur);",
        "-webkit-backdrop-filter: var(--sidebar-shell-blur);",
    ):
        assert declaration in sidebar_rule
    assert "padding:" not in sidebar_rule
    assert "color-mix(in srgb, var(--theme-background) 62%, transparent);" not in sidebar_rule


def test_settings_category_navigation_uses_compact_shared_geometry() -> None:
    """Keep every Settings category row and its active pill on the 36px contract."""
    stylesheet = _stylesheet()
    nav_start = stylesheet.index(".settings-category-nav {")
    nav_rule = stylesheet[nav_start:stylesheet.index("\n}", nav_start)]
    pill_start = stylesheet.index(".settings-category-nav::before {")
    pill_rule = stylesheet[pill_start:stylesheet.index("\n}", pill_start)]
    item_start = stylesheet.index(".settings-category-nav-item {")
    item_rule = stylesheet[item_start:stylesheet.index("\n}", item_start)]

    assert "--settings-category-nav-item-block-size: 36px;" in nav_rule
    assert "--settings-category-nav-item-padding-block: 4px;" in nav_rule
    assert "--settings-category-nav-item-gap: 8px;" in nav_rule
    assert "gap: var(--settings-category-nav-item-gap);" in nav_rule
    assert "height: var(--settings-category-nav-item-block-size);" in pill_rule
    assert "var(--settings-category-nav-item-block-size) + var(--settings-category-nav-item-gap)" in pill_rule
    assert "min-height: var(--settings-category-nav-item-block-size);" in item_rule
    assert "padding: var(--settings-category-nav-item-padding-block) 12px;" in item_rule


def test_technical_text_aliases_resolve_to_the_approved_base_family() -> None:
    """Prevent legacy mono aliases from bypassing the approved typeface."""
    stylesheet = _stylesheet()

    assert "--font-family-technical: var(--font-family-base);" in stylesheet
    assert "--font-family-technical-mono: var(--font-family-technical);" in stylesheet
    assert "--font-family-mono-cjk: var(--font-family-technical);" in stylesheet
    assert "--font-family-mono: var(--font-family-technical);" in stylesheet
    assert "font-family: monospace;" not in stylesheet
    for selector in (
        "#chatgpt_tunnel_id.text-input-control,",
        ".agent-monospace-input.text-input-control,",
        ".settings-agent-system-prompt {",
    ):
        rule_start = stylesheet.index(selector)
        rule = stylesheet[rule_start:stylesheet.index("\n}", rule_start)]
        assert "font-family: var(--font-mono);" in rule


def test_settings_agent_system_prompts_use_the_approved_typeface_alias() -> None:
    """Keep both operating-system prompts on the approved technical alias."""
    stylesheet = _stylesheet()
    prompt_start = stylesheet.index(".settings-agent-system-prompt {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]

    assert "font-family: var(--font-mono);" in prompt_rule
    assert "font-family: monospace;" not in prompt_rule


def test_beta_dock_uses_the_shared_sparkles_asset() -> None:
    """Keep the optional Beta destination on the cross-project Dock symbol."""
    template = (
        PROJECT_ROOT / "app" / "web" / "templates" / "_sidebar_dock.html"
    ).read_text(encoding="utf-8")
    asset = PROJECT_ROOT / "app" / "web" / "static" / "images" / "sparkles.2.svg"

    assert "filename='images/sparkles.2.svg'" in template
    assert asset.is_file()


def test_browser_session_title_reuses_regular_untagged_link_contract() -> None:
    """Keep cached session titles readable without browser-default underlines."""
    stylesheet = _stylesheet()
    title_start = stylesheet.index(".browser-session-table-title,")
    title_rule = stylesheet[title_start:stylesheet.index("\n}", title_start)]

    for token in (
        "font-size: var(--font-ui-lg);",
        "font-weight: var(--font-weight-regular);",
        "text-decoration: none;",
    ):
        assert token in title_rule


def test_browser_session_updated_link_reuses_untagged_link_contract() -> None:
    """Keep updated timestamps readable without browser-default underlines."""
    stylesheet = _stylesheet()
    updated_start = stylesheet.index("\n.browser-session-table-updated-link {")
    updated_rule = stylesheet[updated_start:stylesheet.index("\n}", updated_start)]

    assert "text-decoration: none;" in updated_rule


def test_browser_session_counts_reuse_regular_weight_and_roomy_cell_padding() -> None:
    """Keep session message counts legible and separated from adjacent columns."""
    stylesheet = _stylesheet()
    count_start = stylesheet.index(".events-table tbody td.browser-session-table-count {")
    count_rule = stylesheet[count_start:stylesheet.index("\n}", count_start)]

    for token in (
        "font-weight: var(--font-weight-regular);",
        "padding-inline: 10px;",
    ):
        assert token in count_rule


def test_cache_workspace_reuses_the_shared_title_rail_and_scroll_layer() -> None:
    """Keep Cache title and Events flow inside the named scroll layer."""
    stylesheet = _stylesheet()

    for token in (
        "--layout-edge-gap: var(--page-edge-pad);",
        "--layout-global-anchor-inset: calc(var(--layout-edge-gap) * 2);",
        "--layout-global-action-gap: 10px;",
        "--layout-sidebar-dock-bottom-gap: var(--layout-edge-gap);",
        "--workspace-title-rail-pad-block-start: var(--page-edge-pad);",
        "--workspace-title-rail-height: calc(var(--workspace-title-rail-pad-block-start) + var(--workspace-title-rail-control-height));",
        ".cache-overview-title-card {",
        "min-height: var(--workspace-title-rail-height);",
        "padding: var(--workspace-title-rail-pad-block-start) var(--workspace-article-pad-inline) 0;",
        ".cache-overview-title-card > .report-heading-row {",
        "min-height: var(--workspace-title-rail-control-height);",
        ".app-shell.is-sidebar-collapsed .cache-overview-title-card,",
        "padding-inline-start: var(--workspace-title-rail-collapsed-pad-inline-start);",
        ".cache-workspace-content {",
        "overflow-y: auto;",
        "padding-inline-end: 68px;",
        ".cache-overview-title-card .report-heading {",
        "text-wrap: balance;",
        "height: auto;",
    ):
        assert token in stylesheet

    assert (
        "main[data-cache-page] #workspace_panel > .workspace-header > "
        ".cache-workspace-content > #overview {"
    ) not in stylesheet


def test_browser_prompt_source_header_is_centered() -> None:
    """Keep the saved-prompts Source header aligned with its centered marks."""
    stylesheet = _stylesheet()
    rule_start = stylesheet.index(".browser-prompt-table .browser-prompt-col-source {")
    rule = stylesheet[rule_start:stylesheet.index("\n}", rule_start)]

    assert "text-align: center;" in rule


def test_browser_summary_metric_layout_uses_foundation_card_width() -> None:
    """Keep ordinary browser summary metrics on Foundation card geometry."""
    stylesheet = _stylesheet()
    assert ".browser-metric-grid:not(.browser-session-metric-grid) > .metric-card strong {" not in stylesheet

    card_start = stylesheet.index(
        ".browser-metric-grid:not(.browser-session-metric-grid) > .metric-card {"
    )
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    assert "width: 192px;" in card_rule
    assert "border-radius:" not in card_rule


def test_browser_summary_metric_contract_reuses_foundation_for_siblings() -> None:
    """Apply Foundation to every ordinary three-column summary card."""
    stylesheet = _stylesheet()

    selector = ".browser-metric-grid:not(.browser-session-metric-grid) > .metric-card"
    card_selector = f"{selector} {{"
    assert stylesheet.count(card_selector) == 2
    assert ".browser-prompts-primary-metric {" not in stylesheet
    assert ".browser-prompts-primary-metric strong {" not in stylesheet
    assert ".browser-media-primary-metric strong {" not in stylesheet

    narrow_rule_start = stylesheet.rindex(card_selector)
    narrow_rule = stylesheet[narrow_rule_start:stylesheet.index("\n}", narrow_rule_start)]
    assert "width: 100%;" in narrow_rule


def test_metric_labels_use_the_shared_regular_weight_token() -> None:
    """Keep Workspace metric labels aligned with the Agent field-label reference."""
    stylesheet = _stylesheet()
    label_start = stylesheet.index(".metric-label {")
    label_rule = stylesheet[label_start:stylesheet.index("\n}", label_start)]

    for token in (
        "min-height: var(--workspace-metric-card-label-min-height);",
        "font-size: var(--workspace-metric-label-font-size);",
        "line-height: var(--workspace-metric-label-line-height);",
        "letter-spacing: var(--workspace-metric-label-letter-spacing);",
        "font-weight: var(--workspace-metric-label-font-weight);",
        "color: var(--workspace-metric-label-color);",
    ):
        assert token in label_rule
    assert "font-weight: var(--font-weight-semibold);" not in label_rule


def test_browser_prompt_table_reallocates_space_after_saved_column_removal() -> None:
    """Keep the remaining saved-prompts columns sized without a dead gap."""
    stylesheet = _stylesheet()

    assert ".browser-prompt-table .browser-prompt-col-added {" not in stylesheet
    content_start = stylesheet.index(".browser-prompt-table .browser-prompt-col-content {")
    content_rule = stylesheet[content_start:stylesheet.index("\n}", content_start)]
    source_start = stylesheet.index(".browser-prompt-table .browser-prompt-col-source {")
    source_rule = stylesheet[source_start:stylesheet.index("\n}", source_start)]
    remarks_start = stylesheet.index(".browser-prompt-table .browser-prompt-col-remarks {")
    remarks_rule = stylesheet[remarks_start:stylesheet.index("\n}", remarks_start)]

    assert "width: var(--browser-prompt-content-width);" in content_rule
    assert "width: var(--browser-prompt-source-width);" in source_rule
    assert "width: var(--browser-prompt-remarks-width);" in remarks_rule


def test_browser_prompt_copy_action_is_hidden_until_prompt_hover_or_focus() -> None:
    """Keep prompt copying discoverable without occupying the prompt content."""
    stylesheet = _stylesheet()

    copy_start = stylesheet.index(".browser-prompt-table-prompt-cell .browser-prompt-copy-button {")
    copy_rule = stylesheet[copy_start:stylesheet.index("\n}", copy_start)]
    assert "position: absolute;" in copy_rule
    assert "opacity: 0;" in copy_rule
    assert "pointer-events: none;" in copy_rule
    assert ".browser-prompt-table tbody tr:hover .browser-prompt-copy-button" in stylesheet
    assert ".browser-prompt-table-prompt-cell:focus-within .browser-prompt-copy-button" in stylesheet


def test_browser_prompt_remarks_use_pill_tags_and_stored_controls() -> None:
    """Keep saved prompt remarks compact, removable, and keyboard reachable."""
    stylesheet = _stylesheet()

    tag_start = stylesheet.index("\n.browser-prompt-tag {") + 1
    tag_rule = stylesheet[tag_start:stylesheet.index("\n}", tag_start)]
    assert "border-radius: var(--radius-pill);" in tag_rule
    assert ".browser-prompt-remark-editor input {" in stylesheet
    assert ".browser-prompt-remark-add {" not in stylesheet
    assert ".browser-prompt-remark-add:focus-visible" not in stylesheet
    input_start = stylesheet.index('.browser-prompt-remark-editor input[type="text"] {')
    input_rule = stylesheet[input_start:stylesheet.index("\n}", input_start)]
    assert "min-height: 30px;" in input_rule
    assert "height: 30px;" in input_rule
    assert "border: 0;" in input_rule
    assert "border-radius: var(--radius-pill);" in input_rule
    assert "font-size: var(--font-size-3);" in input_rule


def test_browser_session_messages_wrap_rich_content_inside_fixed_cells() -> None:
    """Keep code blocks and nested tables inside the session message column."""
    stylesheet = _stylesheet()

    message_start = stylesheet.index(".browser-session-table-message {")
    message_rule = stylesheet[message_start:stylesheet.index("\n}", message_start)]
    pre_start = stylesheet.index(".browser-session-table-message pre {")
    pre_rule = stylesheet[pre_start:stylesheet.index("\n}", pre_start)]
    code_start = stylesheet.index(".browser-session-table-message pre code {")
    code_rule = stylesheet[code_start:stylesheet.index("\n}", code_start)]
    nested_table_start = stylesheet.index(".browser-session-table-message table {")
    nested_table_rule = stylesheet[nested_table_start:stylesheet.index("\n}", nested_table_start)]

    for token in (
        "box-sizing: border-box;",
        "width: 100%;",
        "min-width: 0;",
        "max-width: 100%;",
        "overflow-x: auto;",
        "overflow-wrap: anywhere;",
        "word-break: break-word;",
    ):
        assert token in message_rule
    assert ".browser-session-table-message > * {" in stylesheet
    assert ".browser-session-table-message img," in stylesheet
    detail_table_start = stylesheet.index(".browser-session-detail-table {")
    detail_table_rule = stylesheet[detail_table_start:stylesheet.index("\n}", detail_table_start)]
    assert "width: 100%;" in detail_table_rule
    assert "min-width: 0;" in detail_table_rule
    message_cell_start = stylesheet.index(".browser-session-detail-table tbody > tr > td:last-child {")
    message_cell_rule = stylesheet[message_cell_start:stylesheet.index("\n}", message_cell_start)]
    assert "padding-right: 18px;" in message_cell_rule
    for token in (
        "box-sizing: border-box;",
        "max-width: 100%;",
        "overflow-x: auto;",
        "white-space: pre-wrap;",
        "overflow-wrap: anywhere;",
        "word-break: break-word;",
    ):
        assert token in pre_rule
    for token in ("white-space: inherit;", "overflow-wrap: inherit;", "word-break: inherit;"):
        assert token in code_rule
    for token in ("width: 100%;", "max-width: 100%;", "table-layout: fixed;"):
        assert token in nested_table_rule
    placeholder_start = stylesheet.index(
        ".browser-session-table-message .browser-zhihu-image-placeholder {"
    )
    placeholder_rule = stylesheet[
        placeholder_start:stylesheet.index("\n}", placeholder_start)
    ]
    for token in (
        "display: block;",
        "width: 43px;",
        "height: 31px;",
        'mask: url("/static/images/photo.badge.arrow.down.svg") center/contain no-repeat;',
    ):
        assert token in placeholder_rule


def test_browser_session_messages_default_to_compact_vertical_disclosure() -> None:
    """Keep long session messages compact until their standard control is activated."""
    stylesheet = _stylesheet()

    for token in (
        ".browser-session-table-message-shell {",
        ".browser-session-table-message-shell:not(.is-expanded) .browser-session-table-message {",
        "max-height: min(20rem, 42svh);",
        "overflow-y: hidden;",
        ".browser-session-table-message-shell.is-collapsible:not(.is-expanded) .browser-session-table-message::after {",
        ".browser-session-message-toggle {",
        "border-radius: 50%;",
        ".browser-session-message-toggle[hidden] {",
        ".browser-session-message-toggle-icon {",
        'mask: url("/static/images/rectangle.expand.vertical.svg") center/contain no-repeat;',
        ".browser-session-message-toggle[aria-expanded=\"true\"] .browser-session-message-toggle-icon {",
        'mask-image: url("/static/images/rectangle.compress.vertical.svg");',
    ):
        assert token in stylesheet


def test_browser_workspace_prefers_simplified_chinese_font_fallbacks() -> None:
    """Keep Local resources text rendered with Simplified Chinese glyph forms."""
    stylesheet = _stylesheet()
    workspace_start = stylesheet.index(".browser-workspace {")
    workspace_rule = stylesheet[workspace_start:stylesheet.index("\n}", workspace_start)]
    font_family = "font-family: var(--font-family-base);"

    assert font_family in workspace_rule
    cjk_token_start = stylesheet.index('--font-family-cjk:')
    cjk_token = stylesheet[cjk_token_start:stylesheet.index("\n", cjk_token_start)]
    assert cjk_token.index('"PingFang SC"') < cjk_token.index('"Microsoft YaHei"')
    assert cjk_token.index('"Microsoft YaHei"') < cjk_token.index('"Noto Sans CJK SC"')


def test_browser_workspace_reuses_the_shared_title_rail_and_content_card() -> None:
    """Keep Local resources on the same title-rail/content-card workspace contract."""
    stylesheet = _stylesheet()
    summary_start = stylesheet.index(".browser-summary-card {")
    summary_rule = stylesheet[summary_start:stylesheet.index("\n}", summary_start)]
    content_start = stylesheet.index(".browser-content-card {")
    content_rule = stylesheet[content_start:stylesheet.index("\n}", content_start)]
    text_card_start = stylesheet.index(".browser-text-summary-card {")
    text_card_rule = stylesheet[text_card_start:stylesheet.index("\n}", text_card_start)]
    heading_start = stylesheet.index(".browser-summary-card .report-heading {")
    heading_rule = stylesheet[heading_start:stylesheet.index("\n}", heading_start)]

    assert "display: flex;" in summary_rule
    assert "flex: 0 0 auto;" in summary_rule
    assert "width: min(100%, var(--layout-content-width));" in summary_rule
    assert "max-width: var(--layout-content-width);" in summary_rule
    assert "min-height: calc(var(--workspace-title-rail-control-height) + var(--workspace-article-pad-block-start));" in summary_rule
    assert "padding: var(--workspace-article-pad-block-start) var(--workspace-article-pad-inline) 0;" in summary_rule
    assert "border: 0;" in summary_rule
    assert "background: transparent;" in summary_rule
    assert "box-shadow: none;" in summary_rule
    assert "backdrop-filter: none;" in summary_rule
    assert "font-size: var(--font-card-title);" in heading_rule
    assert "font-weight: var(--font-weight-medium);" in heading_rule
    assert "line-height: 1;" in heading_rule
    assert "letter-spacing: 0;" in heading_rule
    assert "display: flex;" in content_rule
    assert "flex: 1 1 0;" in content_rule
    assert "padding: 0 var(--workspace-article-pad-inline) var(--sidebar-dock-bottom-gap);" in content_rule
    assert "overflow: visible;" in text_card_rule
    assert ".workspace > .workspace-header:first-child > .browser-summary-card {" in stylesheet
    assert ".workspace > .workspace-header:first-child > .workspace-article-card:not(.cache-overview-title-card):not(.browser-summary-card) {" in stylesheet
    assert "html.sidebar-memory-collapsed .app-shell .workspace > .workspace-header:first-child > .workspace-summary-card:first-child:not(.cache-overview-title-card) {" in stylesheet
    assert "padding-inline-start: var(--workspace-title-rail-collapsed-pad-inline-start);" in stylesheet
    assert ".browser-workspace-header {" in stylesheet
    assert "grid-template-rows: auto minmax(0, 1fr);" in stylesheet
    assert ".browser-text-summary-card .browser-session-table-shell {" in stylesheet
    assert ".browser-text-summary-card .browser-session-table-scroll {" in stylesheet


def test_global_quick_actions_reuse_the_sibling_shell_positioning_contract() -> None:
    """Keep the theme action on the same top/right contract as the sibling shell."""
    stylesheet = _stylesheet()
    token_start = stylesheet.index("--global-quick-actions-right:")
    token_line = stylesheet[token_start:stylesheet.index("\n", token_start)]
    action_start = stylesheet.index(".global-quick-actions {")
    action_rule = stylesheet[action_start:stylesheet.index("\n}", action_start)]

    assert token_line == "--global-quick-actions-right: var(--layout-global-anchor-right);"
    assert "top: var(--global-quick-actions-top);" in action_rule
    assert "right: var(--global-quick-actions-right);" in action_rule

    touch_contract_start = stylesheet.index("/* Keep the touch target stationary")
    overlay_start = stylesheet.rfind("@media (max-width: 900px) {", 0, touch_contract_start)
    overlay_rule = stylesheet[overlay_start:touch_contract_start]
    assert overlay_rule.count("--sidebar-toggle-x: calc(") == 1
    for token in (
        "var(--layout-sidebar-overlay-inline-size)",
        "left: var(--layout-global-anchor-left);",
        "- var(--sidebar-overlay-toggle-inset)",
        "- var(--layout-edge-gap)",
        "- var(--settings-round-icon-button-size)",
    ):
        assert token in overlay_rule


def test_browser_picker_arrow_matches_the_shared_select_arrow() -> None:
    """Keep every picker arrow painted with its trigger text color."""
    stylesheet = _stylesheet()
    arrow_start = stylesheet.index("\n.browser-picker-trigger-chevron {") + 1
    arrow_rule = stylesheet[arrow_start:stylesheet.index("\n}", arrow_start)]

    for token in (
        "width: var(--shared-select-chevron-width);",
        "height: var(--shared-select-chevron-height);",
        "color: var(--text);",
        "font-size: 0;",
        "background-color: currentColor;",
        "mask: var(--shared-select-chevron-mask) center / contain no-repeat;",
        "-webkit-mask: var(--shared-select-chevron-mask) center / contain no-repeat;",
        "transform: rotate(var(--shared-select-chevron-closed-rotation));",
        "transition: transform var(--shared-select-chevron-transition-duration) var(--motion-standard);",
    ):
        assert token in arrow_rule
    assert "--shared-select-chevron-closed-rotation: -90deg;" in stylesheet
    assert "--shared-select-chevron-open-rotation: 0deg;" in stylesheet
    for selector in (
        ".cache-source-switcher-combobox.is-cache-source-menu-open .browser-picker-trigger-chevron {",
        ".browser-session-panel.is-browser-menu-open .browser-picker-trigger-chevron {",
        ".agent-combobox.is-agent-combobox-open .browser-picker-trigger-chevron {",
        '.trade-strategy-trigger[aria-expanded="true"] .browser-picker-trigger-chevron {',
    ):
        rule_start = stylesheet.index(selector)
        rule = stylesheet[rule_start:stylesheet.index("\n}", rule_start)]
        assert "transform: rotate(var(--shared-select-chevron-open-rotation));" in rule

    select_start = stylesheet.index(".browser-filter-form select.form-select {")
    select_rule = stylesheet[select_start:stylesheet.index("\n}", select_start)]
    for token in (
        "appearance: none;",
        "-webkit-appearance: none;",
        "padding-inline-end: 34px;",
        "background-image: none;",
    ):
        assert token in select_rule

    native_fallback_start = stylesheet.index(
        ".browser-filter-field:has(> select.form-select)::after {"
    )
    native_fallback_rule = stylesheet[
        native_fallback_start:stylesheet.index("\n}", native_fallback_start)
    ]
    for token in (
        "right: 10px;",
        "bottom: calc(var(--control-form-height) / 2 + 4px);",
        "background-color: var(--text);",
        "mask: var(--browser-picker-chevron-image) center / 12px 8px no-repeat;",
        "-webkit-mask: var(--browser-picker-chevron-image) center / 12px 8px no-repeat;",
    ):
        assert token in native_fallback_rule

    assert "fill='currentColor'" in stylesheet
    assert 'content: "\\25BE";' not in stylesheet


def test_browser_picker_icon_shells_are_perfect_circles() -> None:
    """Keep every selected picker icon background circular at each supported size."""
    stylesheet = _stylesheet()
    selectors = (
        ".browser-picker-selected-icon-shell {",
        ".cache-source-switcher-trigger .browser-picker-selected-icon-shell,\n"
        ".cache-browser-session-trigger .browser-picker-selected-icon-shell {",
        ".agent-os-combobox .browser-picker-selected-icon-shell {",
        ".browser-source-filter-trigger .browser-picker-selected-icon-shell {",
    )
    for selector in selectors:
        selector_start = stylesheet.index(selector)
        selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
        assert "border-radius: var(--radius-pill);" in selector_rule


def test_browser_picker_icon_plate_is_dark_theme_only() -> None:
    """Keep selected logos bare in Light mode and protected in every Dark mode."""
    stylesheet = _stylesheet()
    root_start = stylesheet.index(":root {")
    root_rule = stylesheet[root_start:stylesheet.index("\n}", root_start)]
    shell_start = stylesheet.index("\n.browser-picker-selected-icon-shell {") + 1
    shell_rule = stylesheet[shell_start:stylesheet.index("\n}", shell_start)]

    assert "--browser-picker-selected-icon-background: transparent;" in root_rule
    assert "--browser-picker-selected-icon-shadow: none;" in root_rule
    assert "background: var(--browser-picker-selected-icon-background);" in shell_rule
    assert "box-shadow: var(--browser-picker-selected-icon-shadow);" in shell_rule

    dark_background = (
        "--browser-picker-selected-icon-background: color-mix(in srgb, "
        "var(--theme-color-white-adaptive) 72%, transparent);"
    )
    dark_shadow = (
        "--browser-picker-selected-icon-shadow: inset 0 1px 0 color-mix(in srgb, "
        "var(--theme-glass-highlight) 100%, transparent);"
    )
    assert stylesheet.count(dark_background) == 3
    assert stylesheet.count(dark_shadow) == 3


def test_desktop_page_exposes_sidebar_effects_until_the_viewport_boundary() -> None:
    """Open the centered desktop shell while bounding the overlay layout."""
    stylesheet = _stylesheet()
    page_start = stylesheet.index("\n.page {") + 1
    page_rule = stylesheet[page_start:stylesheet.index("\n}", page_start)]
    assert "overflow: visible;" in page_rule

    responsive_start = stylesheet.index("@media (max-width: 900px) {")
    responsive_page_start = stylesheet.index(
        "\n    .page {\n        overflow: hidden;", responsive_start
    ) + 1
    responsive_page_rule = stylesheet[
        responsive_page_start:stylesheet.index("\n    }", responsive_page_start)
    ]
    assert "overflow: hidden;" in responsive_page_rule


def test_browser_content_mode_reuses_the_sibling_optimistic_navigation_skeleton() -> None:
    """Keep content-mode navigation on the sibling's skeleton and motion contract."""
    stylesheet = _stylesheet()

    for token in (
        ".navigation-skeleton-root {",
        ".navigation-skeleton-card,",
        ".navigation-skeleton-line {",
        "animation: browser-navigation-skeleton-sheen 1.15s var(--motion-shimmer) infinite;",
        ".browser-navigation-skeleton-root {",
        ".browser-navigation-skeleton-heading {",
        ".browser-navigation-skeleton-metrics {",
        ".browser-navigation-skeleton-results {",
        "@keyframes browser-navigation-skeleton-sheen {",
        "@media (prefers-reduced-motion: reduce) {",
    ):
        assert token in stylesheet

def test_agent_workspace_reuses_shared_glass_and_responsive_tokens() -> None:
    """Keep the fourth dock item and Agent workspace aligned with the shared shell."""
    stylesheet = _stylesheet()
    assert re.match(r"/\* Code version: v\d+\.\d+\.\d+(?:-[\w.]+)? \*/", stylesheet)

    for token in (
        "transform var(--sidebar-motion-duration) var(--motion-emphasized);",
        ".dock-icon-agent",
        'mask: url("/static/images/arrow.uturn.up.circle.svg")',
        '.settings-category-nav-item-browser {\n    --settings-category-icon-url: url("/static/images/safari.svg");',
        '.settings-nav-item-browser { --settings-category-icon-url: url("/static/images/safari.svg"); }',
        '.settings-category-nav-item-llm {\n    --settings-category-icon-url: url("/static/images/wand.and.sparkles.inverse.svg");',
        '.settings-nav-item-llm { --settings-category-icon-url: url("/static/images/wand.and.sparkles.inverse.svg"); }',
        '.settings-category-nav-item-agent {\n    --settings-category-icon-url: url("/static/images/arrow.uturn.up.circle.svg");',
        '.settings-nav-item-agent { --settings-category-icon-url: url("/static/images/arrow.uturn.up.circle.svg"); }',
        "width: 22px;",
        "height: 22px;",
        "/* Browser-mediated Computer Use Agent. */",
        ".agent-connect-fields {",
        "grid-template-columns: minmax(0, 1fr);",
        "gap: 14px;",
        ".agent-platform-combobox .browser-session-trigger-leading {",
        "flex: 1 1 auto;",
        ".agent-response-question-header.browser-session-table-message-shell {",
        ".agent-response-question {",
        "font-size: 17px;",
        ".agent-response-answer {",
        "font-size: var(--font-size-5);",
        ".agent-response-answer-content {",
        ".agent-response-pagination {",
        ".agent-platform-combobox .trade-strategy-trigger-label.browser-session-trigger-label {",
        ".agent-platform-combobox .browser-picker-selected-icon-shell {",
        ".agent-os-combobox .browser-picker-selected-icon-shell {",
        ".agent-os-combobox .browser-picker-option-icon {",
        ".agent-os-combobox .agent-combobox-option {",
        ".agent-combobox-loading-spinner {",
        ".agent-response-status {",
        ".agent-response-status-indicator {",
        ".agent-response-status-dot {",
        ".agent-response-status-spinner {",
        ".agent-conversation-link.is-traditional-handoff {",
        ".agent-conversation-link-label {",
        'background-image: url("/static/images/browser.edge.png");',
        ".agent-combobox-dropdown .trade-strategy-dropdown-option,",
        "font-weight: var(--font-weight-regular);",
        ".browser-session-status-item {",
        ".browser-session-status-terminal-checkmark {",
        ".browser-session-status-card-compact .agent-terminal-execution-status {",
        ".agent-combobox.is-agent-combobox-open .agent-combobox-dropdown:not([hidden]) {",
        ".agent-port-field {",
        "grid-column: auto;",
        ".settings-category-nav-item-agent {",
        "--settings-category-active-index: 5;",
        ".agent-workspace-grid {",
        "grid-template-columns: minmax(0, 1fr);",
        "grid-template-rows: minmax(0, 1fr);",
        ".agent-summary-card {",
        "box-sizing: border-box;",
        "padding: var(--workspace-title-rail-pad-block-start)",
        ".report-card.agent-summary-card {",
        "border-radius: 0;",
        "background: transparent;",
        "box-shadow: none;",
        "backdrop-filter: none;",
        "-webkit-backdrop-filter: none;",
        ".agent-summary-card > .report-heading-row {",
        ".agent-summary-card > .report-heading-row > div {",
        "align-items: center;",
        ".workspace > .workspace-header:first-child > .workspace-article-card:not(.cache-overview-title-card).agent-summary-card {",
        "padding-top: var(--workspace-title-rail-pad-block-start);",
        ".agent-task-card {",
        "display: flex;",
        ".agent-task-card > .agent-response-card,",
        "min-height: 0;",
        ".agent-composer-shell:focus-within {",
        ".agent-composer-submit-icon {",
        ".agent-composer-submit.is-stop .agent-composer-submit-icon {",
        ".agent-composer-submit.is-resume .agent-composer-submit-icon {",
        'mask-image: url("/static/images/stop.fill.svg");',
        "border-radius: var(--radius-soft);",
        ".agent-activity-panel {",
        ".agent-activity-list {",
        "overflow-y: auto;",
        ".agent-activity-item[data-status=\"completed\"] .agent-activity-status {",
        ".settings-agent-runtime-status {",
        ".agent-response-output {",
        "overflow-y: auto;",
            '"PingFang SC", "PingFang TC", "PingFang HK", "Microsoft YaHei", "Microsoft JhengHei"',
        ".agent-response-output h1,",
        "font-size: var(--font-card-title);",
        ".settings-agent-system-prompt {",
        ".settings-agent-limit-grid {",
        "@media (max-width: 1100px) {",
    ):
        assert token in stylesheet


def test_tunnel_scrollport_and_step_flow_follow_shared_layout_contract() -> None:
    """Keep one scroll owner and a structural process-list track between steps."""
    stylesheet = _stylesheet()

    workspace_selector = 'main.agent-page[data-agent-connection-mode="tunnel"] .agent-workspace {'
    workspace_start = stylesheet.index(workspace_selector)
    workspace_rule = stylesheet[workspace_start:stylesheet.index("\n}", workspace_start)]
    assert "overflow: visible;" in workspace_rule

    grid_selector = 'main.agent-page[data-agent-connection-mode="tunnel"] .agent-workspace-grid {'
    grid_start = stylesheet.index(grid_selector)
    grid_rule = stylesheet[grid_start:stylesheet.index("\n}", grid_start)]
    assert "overflow-y: auto;" in grid_rule
    assert "scroll-padding-block-end: var(--layout-physical-effect-bleed);" in grid_rule
    assert "padding-block-end: var(--layout-physical-effect-bleed);" in grid_rule

    step_start = stylesheet.index(".process-list > .process-list-step {")
    step_rule = stylesheet[step_start:stylesheet.index("\n}", step_start)]
    assert "position: relative;" in step_rule
    assert (
        "grid-template-columns: var(--process-list-marker-size) minmax(0, 1fr);"
        in step_rule
    )
    assert "border: 0;" in step_rule
    assert ".process-list-step:first-child" not in stylesheet
    assert ".process-list-step:last-child" not in stylesheet
    assert ".process-list-step:nth-child" not in stylesheet
    assert ".agent-tunnel-onboarding-step-continued" not in stylesheet

    process_list_start = stylesheet.index(".process-list {")
    process_list_rule = stylesheet[
        process_list_start:stylesheet.index("\n}", process_list_start)
    ]
    assert "gap: var(--process-list-step-gap);" in process_list_rule
    assert "list-style: none;" in process_list_rule

    connector_start = stylesheet.index(
        ".process-list-step[data-process-continues]::before {"
    )
    connector_rule = stylesheet[
        connector_start:stylesheet.index("\n}", connector_start)
    ]
    for token in (
        "inset-block-start: calc(var(--process-list-marker-size) + var(--process-list-marker-halo-width));",
        "inset-block-end: calc(var(--process-list-marker-halo-width) - var(--process-list-step-gap));",
        "inset-inline-start: calc((var(--process-list-marker-size) - var(--process-list-connector-width)) / 2);",
        "width: var(--process-list-connector-width);",
        "border-radius: var(--radius-pill);",
        "background: var(--process-list-connector-color);",
        'content: "";',
    ):
        assert token in connector_rule

    root_start = stylesheet.index(":root {")
    root_rule = stylesheet[root_start:stylesheet.index("\n}", root_start)]
    for token in (
        "--collapse-section-gap: 8px;",
        "--collapse-icon-size: 12px;",
        "--collapse-icon-height: 8px;",
        "--collapse-icon-gap: 8px;",
        '--collapse-icon-closed: url("data:image/svg+xml,',
        "--collapse-icon-closed-rotation: -90deg;",
        "--collapse-icon-open: var(--collapse-icon-closed);",
        "--collapse-icon-open-rotation: 0deg;",
        "--collapse-summary-padding: 10px 0;",
        "--collapse-body-padding: 0 10px 10px;",
        "--collapse-font-size: var(--font-ui-lg);",
        "--collapse-font-weight: var(--font-weight-medium);",
    ):
        assert token in root_rule
    assert stylesheet.count("--collapse-icon-closed:") == 1
    assert stylesheet.count("--collapse-icon-closed-rotation:") == 1
    assert stylesheet.count("--collapse-icon-open-rotation:") == 1
    assert stylesheet.count("--collapse-summary-padding:") == 1

    summary_icon_start = stylesheet.index(".ui-collapse > summary::after {")
    summary_icon_rule = stylesheet[
        summary_icon_start:stylesheet.index("\n}", summary_icon_start)
    ]
    assert "mask: var(--collapse-icon-closed) center/contain no-repeat;" in summary_icon_rule
    assert "-webkit-mask: var(--collapse-icon-closed) center/contain no-repeat;" in summary_icon_rule
    assert "transform: rotate(var(--collapse-icon-closed-rotation));" in summary_icon_rule
    assert "data:image" not in summary_icon_rule
    summary_open_start = stylesheet.index(".ui-collapse[open] > summary::after {")
    summary_open_rule = stylesheet[
        summary_open_start:stylesheet.index("\n}", summary_open_start)
    ]
    assert "mask-image: var(--collapse-icon-open);" in summary_open_rule
    assert "-webkit-mask-image: var(--collapse-icon-open);" in summary_open_rule
    assert "transform: rotate(var(--collapse-icon-open-rotation));" in summary_open_rule
    shared_body_start = stylesheet.index(".ui-collapse-body {")
    shared_body_rule = stylesheet[
        shared_body_start:stylesheet.index("\n}", shared_body_start)
    ]
    assert "padding: var(--collapse-body-padding);" in shared_body_rule
    guide_body_start = stylesheet.index(".agent-tunnel-guide > .agent-tunnel-guide-body {")
    guide_body_rule = stylesheet[guide_body_start:stylesheet.index("\n}", guide_body_start)]
    assert "overflow-x: auto;" in guide_body_rule
    assert "overflow-y: hidden;" in guide_body_rule
    assert "overscroll-behavior-inline: contain;" in guide_body_rule
    narrow_guide_start = stylesheet.index("@media (max-width: 760px) {")
    narrow_guide_rule = stylesheet[
        narrow_guide_start:stylesheet.index("\n}", narrow_guide_start) + 2
    ]
    assert ".agent-tunnel-guide-svg" in narrow_guide_rule
    assert "min-width: 720px;" in narrow_guide_rule
    responsive_body_start = stylesheet.index(
        ".agent-tunnel-responsive-guide-list .agent-tunnel-guide > .agent-tunnel-guide-body {"
    )
    responsive_body_rule = stylesheet[
        responsive_body_start:stylesheet.index("\n}", responsive_body_start)
    ]
    assert "overflow: visible;" in responsive_body_rule
    responsive_svg_start = stylesheet.index(
        ".agent-tunnel-responsive-guide-list .agent-tunnel-guide-svg {"
    )
    responsive_svg_rule = stylesheet[
        responsive_svg_start:stylesheet.index("\n}", responsive_svg_start)
    ]
    assert "width: min(100%, 640px);" in responsive_svg_rule
    assert "max-height: 1024px;" in responsive_svg_rule
    assert "min-width: 0;" in responsive_svg_rule

    guide_number_start = stylesheet.index(".agent-tunnel-guide-number {")
    guide_number_rule = stylesheet[
        guide_number_start:stylesheet.index("\n}", guide_number_start)
    ]
    assert "font-size: var(--collapse-font-size);" in guide_number_rule
    assert "line-height: 1.35;" in guide_number_rule
    guide_summary_copy_start = stylesheet.index(".agent-tunnel-guide-summary-copy {")
    guide_summary_copy_rule = stylesheet[
        guide_summary_copy_start:stylesheet.index("\n}", guide_summary_copy_start)
    ]
    assert "display: block;" in guide_summary_copy_rule
    assert "font-size: var(--collapse-font-size);" in guide_summary_copy_rule
    guide_title_start = stylesheet.index(".agent-tunnel-guide-title {")
    guide_title_rule = stylesheet[
        guide_title_start:stylesheet.index("\n}", guide_title_start)
    ]
    guide_description_start = stylesheet.index(".agent-tunnel-guide-description {")
    guide_description_rule = stylesheet[
        guide_description_start:stylesheet.index("\n}", guide_description_start)
    ]
    assert "font-size: inherit;" in guide_title_rule
    assert "font-size: inherit;" in guide_description_rule
    step_number_start = stylesheet.index(".process-list-marker {")
    step_number_rule = stylesheet[
        step_number_start:stylesheet.index("\n}", step_number_start)
    ]
    assert "width: var(--process-list-marker-size);" in step_number_rule
    assert "height: var(--process-list-marker-size);" in step_number_rule
    assert "border-radius: 50%;" in step_number_rule
    assert "var(--process-list-connector-color);" in step_number_rule
    assert "background: var(--process-list-marker-background);" in step_number_rule
    assert "box-shadow:" not in step_number_rule
    assert "color: var(--process-list-marker-color);" in step_number_rule
    assert "font-size: var(--process-list-heading-font-size);" in step_number_rule
    assert "font-weight: var(--process-list-heading-font-weight);" in step_number_rule
    assert "line-height: 1;" in step_number_rule
    step_heading_start = stylesheet.index(".process-list-heading {")
    step_heading_rule = stylesheet[
        step_heading_start:stylesheet.index("\n}", step_heading_start)
    ]
    assert "min-height: var(--process-list-marker-size);" in step_heading_rule
    assert ".guide-button-small" not in stylesheet

    process_tokens_start = stylesheet.index(":root {")
    process_tokens = stylesheet[
        process_tokens_start:stylesheet.index("\n}", process_tokens_start)
    ]
    for token in (
        "--process-list-marker-size: 32px;",
        "--process-list-marker-border-width: 2px;",
        "--process-list-marker-background: transparent;",
        "--process-list-marker-color: var(--accent-text);",
        "--process-list-connector-color: var(--accent-text);",
        "--process-list-connector-width: 2px;",
        "--process-list-step-gap: 24px;",
    ):
        assert token in process_tokens

    guide_motion_start = stylesheet.index(".agent-tunnel-guide::details-content {")
    guide_motion_rule = stylesheet[
        guide_motion_start:stylesheet.index("\n}", guide_motion_start)
    ]
    for token in (
        "block-size: 0;",
        "overflow: clip;",
        "opacity: 0;",
        "block-size var(--motion-duration-emphasized) var(--motion-emphasized)",
        "content-visibility var(--motion-duration-emphasized) allow-discrete",
        "opacity var(--motion-duration-standard) var(--motion-standard)",
    ):
        assert token in guide_motion_rule
    guide_open_start = stylesheet.index(".agent-tunnel-guide[open]::details-content {")
    guide_open_rule = stylesheet[
        guide_open_start:stylesheet.index("\n}", guide_open_start)
    ]
    assert "block-size: auto;" in guide_open_rule
    assert "opacity: 1;" in guide_open_rule
    assert "@starting-style {" in stylesheet
    assert ".agent-tunnel-guide::details-content {\n        transition: none;" in stylesheet

    numbered_list_start = stylesheet.index(".agent-tunnel-numbered-list {")
    numbered_list_rule = stylesheet[
        numbered_list_start:stylesheet.index("\n}", numbered_list_start)
    ]
    assert "list-style: none;" in numbered_list_rule
    substep_number_start = stylesheet.index(".agent-tunnel-substep-number {")
    substep_number_rule = stylesheet[
        substep_number_start:stylesheet.index("\n}", substep_number_start)
    ]
    assert "font-size: inherit;" in substep_number_rule

    action_start = stylesheet.index(".agent-tunnel-action-package > .agent-tunnel-action-package-form,")
    action_rule = stylesheet[action_start:stylesheet.index("\n}", action_start)]
    assert ".agent-tunnel-numbered-copy > .agent-tunnel-action-package-form" in action_rule
    assert "justify-self: end;" in action_rule
    assert "align-self: end;" in action_rule
    assert "flex-direction: column;" in action_rule
    kickoff_editor_start = stylesheet.index(".agent-tunnel-kickoff-editor {")
    kickoff_editor_rule = stylesheet[
        kickoff_editor_start:stylesheet.index("\n}", kickoff_editor_start)
    ]
    assert "border-radius: var(--radius-panel);" in kickoff_editor_rule
    assert "overflow-y: hidden;" in kickoff_editor_rule
    assert "max-height:" not in kickoff_editor_rule
    assert "padding: 8px 12px;" in kickoff_editor_rule
    assert "resize: none;" in kickoff_editor_rule
    assert "background: var(--frosted-glass-background);" in kickoff_editor_rule
    assert "border: var(--frosted-glass-border);" in kickoff_editor_rule
    assert "box-shadow: var(--frosted-glass-shadow);" in kickoff_editor_rule
    assert "backdrop-filter: var(--frosted-glass-blur);" in kickoff_editor_rule
    assert "-webkit-backdrop-filter: var(--frosted-glass-blur);" in kickoff_editor_rule
    kickoff_focus_start = stylesheet.index(".agent-tunnel-kickoff-editor:focus-visible {")
    kickoff_focus_rule = stylesheet[
        kickoff_focus_start:stylesheet.index("\n}", kickoff_focus_start)
    ]
    assert "border-color: var(--theme-accent-primary);" not in kickoff_focus_rule
    bullet_list_start = stylesheet.index(
        ".agent-tunnel-guide-list.agent-tunnel-bullet-list,"
    )
    bullet_list_rule = stylesheet[
        bullet_list_start:stylesheet.index("\n}", bullet_list_start)
    ]
    assert ".agent-tunnel-numbered-list.agent-tunnel-bullet-list" in bullet_list_rule
    assert "list-style: disc outside;" in bullet_list_rule
    assert "padding-inline-start: calc(1.35em + 10px);" in bullet_list_rule

    agent_template = (
        STYLE_PATH.parents[1] / "templates/agent.html"
    ).read_text(encoding="utf-8")
    guide_template = (
        STYLE_PATH.parents[1] / "templates/_agent_tunnel_credential_guides.html"
    ).read_text(encoding="utf-8")
    chatgpt_guide_template = (
        STYLE_PATH.parents[1] / "templates/_agent_tunnel_chatgpt_guides.html"
    ).read_text(encoding="utf-8")
    gemini_guide_template = (
        STYLE_PATH.parents[1] / "templates/_agent_tunnel_gemini_guides.html"
    ).read_text(encoding="utf-8")
    assert guide_template.count('<details class="ui-collapse agent-tunnel-guide"') == 4
    assert guide_template.count('<svg class="agent-tunnel-guide-svg"') == 4
    assert guide_template.count("data-agent-tunnel-guide-scroll") == 0
    assert guide_template.count('role="region"') == 4
    assert 'tabindex="0"' not in guide_template
    assert guide_template.count('aria-labelledby="agent_tunnel_guide_title_') == 4
    lowered_guide_template = guide_template.lower()
    for forbidden_markup in ("<img", "<image", "<foreignobject", "data:image"):
        assert forbidden_markup not in lowered_guide_template
    assert "<circle" not in lowered_guide_template
    assert "guide-window" not in guide_template
    assert guide_template.count('class="guide-card"') == 3
    assert guide_template.count('viewBox="0 0 640 ') == 4
    assert guide_template.count("agent-tunnel-guide-description") == 0
    assert guide_template.count("data-guide-select-chevron") == 4
    assert "m-10 11 5 5 5-5" not in guide_template
    assert "guide-button-small" not in guide_template
    guide_rects = re.findall(r"<rect\b[^>]*>", guide_template)
    assert guide_rects
    assert all(re.search(r'\brx="10"', rect) for rect in guide_rects)
    assert 'data-guide-expiration="never"' in guide_template
    assert 'data-guide-selected="all"' in guide_template
    assert ">Expiration<" in guide_template
    assert ">Never<" in guide_template
    assert ">Permissions<" in guide_template
    assert ">All<" in guide_template
    assert "Read + Use" not in guide_template
    assert "Read and write API resources" in guide_template
    assert re.search(r"tunnel_[0-9a-f]{32}", guide_template, re.IGNORECASE) is None
    assert re.search(r"sk-proj-[A-Za-z0-9_-]{16,}", guide_template) is None
    assert re.search(r"org-[A-Za-z0-9]{12,}", guide_template) is None
    assert "tunnel_••••••••" in guide_template
    assert "sk-proj-••••••••" in guide_template
    assert chatgpt_guide_template.count('<details class="ui-collapse agent-tunnel-guide"') == 2
    assert chatgpt_guide_template.count('<svg class="agent-tunnel-guide-svg"') == 2
    assert chatgpt_guide_template.count('class="guide-card"') == 1
    assert chatgpt_guide_template.count('viewBox="0 0 640 ') == 2
    assert chatgpt_guide_template.count("agent-tunnel-guide-description") == 0
    assert chatgpt_guide_template.count("data-guide-select-chevron") == 2
    assert 'data-guide-selected="tunnel"' in chatgpt_guide_template
    assert 'data-guide-auth="none"' in chatgpt_guide_template
    assert 'href="https://chatgpt.com/plugins"' in chatgpt_guide_template
    lowered_chatgpt_guide_template = chatgpt_guide_template.lower()
    for forbidden_markup in ("<img", "<image", "<foreignobject", "data:image"):
        assert forbidden_markup not in lowered_chatgpt_guide_template
    assert "<circle" not in lowered_chatgpt_guide_template
    chatgpt_guide_rects = re.findall(r"<rect\b[^>]*>", chatgpt_guide_template)
    assert chatgpt_guide_rects
    assert all(re.search(r'\brx="10"', rect) for rect in chatgpt_guide_rects)
    assert agent_template.count('class="agent-tunnel-substep-number"') == 0
    assert gemini_guide_template.count('agent-tunnel-guide-number') == 0
    assert gemini_guide_template.count('agent-tunnel-substep-number') == 0
    assert agent_template.count('agent-tunnel-bullet-list') == 2
    assert guide_template.count('agent-tunnel-bullet-list') == 1
    assert chatgpt_guide_template.count('agent-tunnel-bullet-list') == 1
    assert gemini_guide_template.count('agent-tunnel-bullet-list') == 6
    assert gemini_guide_template.count('<li class="agent-tunnel-guide-item">') == 4
    assert len(re.findall(r'<li class="agent-tunnel-numbered-item(?: [^"]+)?">', gemini_guide_template)) == 6
    assert '<textarea id="agent_gemini_tunnel_kickoff" class="agent-tunnel-kickoff-editor"' in gemini_guide_template
    assert all(
        'agent-tunnel-guide-description' not in summary
        for summary in re.findall(r'<summary>.*?</summary>', gemini_guide_template, re.DOTALL)
    )
    assert gemini_guide_template.count('<p class="agent-tunnel-guide-description">') == 4
    assert agent_template.count('class="process-list agent-tunnel-onboarding-steps" role="list"') == 3
    assert agent_template.count('class="process-list-heading agent-tunnel-step-heading"') == 4
    assert gemini_guide_template.count('class="process-list-heading agent-tunnel-step-heading"') == 4
    assert agent_template.count("data-process-continues") == 3
    assert gemini_guide_template.count("data-process-continues") == 3
    for step_number in range(1, 5):
        marker = (
            '<span class="process-list-marker agent-tunnel-step-number" aria-hidden="true">'
            f"{step_number}</span>"
        )
        assert marker in agent_template
        assert marker in gemini_guide_template
    assert agent_template.count('<h3 class="process-list-heading agent-tunnel-step-heading">') == 4
    assert gemini_guide_template.count('<h3 class="process-list-heading agent-tunnel-step-heading">') == 4
    assert 'class="agent-tunnel-numbered-list agent-tunnel-bullet-list agent-tunnel-credential-fields"' in agent_template
    assert 'class="agent-tunnel-numbered-list agent-tunnel-bullet-list agent-tunnel-kickoff-sequence"' in agent_template
    assert 'class="agent-tunnel-kickoff-editor"' in agent_template
    assert 'data-agent-tunnel-kickoff-next-step aria-live="polite"' in agent_template
    assert 'data-agent-tunnel-kickoff-title' in agent_template
    assert 'data-agent-tunnel-kickoff-action-step' in agent_template
    assert "After creation, allow all actions" not in agent_template

    action_class = 'class="secondary-button agent-tunnel-step-action"'
    assert (
        agent_template.count(action_class)
        + guide_template.count(action_class)
        + chatgpt_guide_template.count(action_class)
        == 6
    )
    assert "settings-inline-button-primary agent-tunnel-step-action" not in (
        agent_template + guide_template + chatgpt_guide_template
    )
    assert "data-agent-tunnel-toggle" not in agent_template

    claude_guide_template = (
        STYLE_PATH.parents[1] / "templates/_agent_tunnel_claude_guides.html"
    ).read_text(encoding="utf-8")
    assert '{% include "_agent_tunnel_claude_guides.html" %}' in agent_template
    assert claude_guide_template.count('class="process-list-heading agent-tunnel-step-heading"') == 4
    assert claude_guide_template.count("data-process-continues") == 3
    assert claude_guide_template.count('<details class="ui-collapse agent-tunnel-guide"') == 6
    assert claude_guide_template.count('<svg class="agent-tunnel-guide-svg"') == 6
    assert claude_guide_template.count('<g transform="scale(0.8888889)">') == 6
    assert claude_guide_template.count('viewBox="0 0 640 ') == 6
    assert claude_guide_template.count("data-agent-tunnel-guide-scroll") == 0
    assert all(
        "agent-tunnel-responsive-guide-list" in guide_list
        for guide_list in re.findall(r'<ul class="agent-tunnel-guide-list[^"]*"', claude_guide_template)
    )
    lowered_claude_guide_template = claude_guide_template.lower()
    for forbidden_markup in ("<img", "<image", "<foreignobject", "data:image", "<circle"):
        assert forbidden_markup not in lowered_claude_guide_template
    claude_guide_rects = re.findall(r"<rect\b[^>]*>", claude_guide_template)
    assert claude_guide_rects
    assert all(re.search(r'\brx="10"', rect) for rect in claude_guide_rects)
    # Command boxes reuse the kickoff editor material and the shared copy action.
    assert claude_guide_template.count('data-agent-tunnel-copy-subject="command"') == 1
    assert claude_guide_template.count("data-agent-tunnel-copy-action") == 2
    assert 'href="https://claude.ai/customize/connectors"' in claude_guide_template
    assert "https://claude.ai/api/mcp/auth_callback" in claude_guide_template


def test_shared_collapse_consumers_keep_native_keyboard_semantics() -> None:
    """Keep every shared disclosure on native details and summary elements."""
    template_root = PROJECT_ROOT / "app/web/templates"
    template_paths = sorted(template_root.glob("*.html"))
    collapse_class = re.compile(r'class="ui-collapse(?:\s|\")')
    native_summary = re.compile(
        r'<details\s+class="ui-collapse[^>]*>\s*<summary(?:\s|>)',
        re.DOTALL,
    )
    native_body = re.compile(
        r'</summary>\s*<div class="ui-collapse-body(?:\s|\")',
        re.DOTALL,
    )

    consumer_count = 0
    for template_path in template_paths:
        template = template_path.read_text(encoding="utf-8")
        collapse_count = len(collapse_class.findall(template))
        if not collapse_count:
            continue
        consumer_count += collapse_count
        assert len(native_summary.findall(template)) == collapse_count, template_path
        assert len(native_body.findall(template)) == collapse_count, template_path

    assert consumer_count > 0


def test_agent_composer_right_aligns_all_footer_controls_with_action_gap() -> None:
    """Keep every Composer footer control anchored to the shell's right edge."""
    stylesheet = _stylesheet()
    footer_start = stylesheet.rfind(".agent-composer-footer {")
    footer_rule = stylesheet[footer_start:stylesheet.index("\n}", footer_start)]

    assert "justify-content: flex-end;" in footer_rule
    assert "gap: 12px;" in footer_rule


def test_agent_combobox_trigger_labels_share_typography_contract() -> None:
    """Keep every Agent trigger label on the 15px UI typography contract."""
    stylesheet = _stylesheet()
    selector = ".agent-combobox-trigger .trade-strategy-trigger-label {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    for token in (
        "font-family: inherit;",
        "font-size: var(--font-ui-lg);",
        "font-weight: var(--font-weight-regular);",
        "line-height: 1.45;",
    ):
        assert token in selector_rule

    model_selector = ".agent-model-trigger,\n.agent-model-trigger .trade-strategy-trigger-label {"
    model_start = stylesheet.index(model_selector)
    model_rule = stylesheet[model_start:stylesheet.index("\n}", model_start)]
    assert "font-weight: var(--font-weight-regular);" in model_rule


def test_agent_model_trigger_uses_fifteen_pixel_type_token() -> None:
    """Keep the selected Agent model label at the requested 15px size."""
    stylesheet = _stylesheet()
    selector = ".agent-model-trigger .trade-strategy-trigger-label {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "font-size: var(--font-size-5);" in selector_rule


def test_agent_composer_triggers_reserve_a_protected_chevron_column() -> None:
    """Keep model and thinking-effort labels separated from their chevrons."""
    stylesheet = _stylesheet()
    selector = ".agent-model-trigger,\n.agent-effort-trigger {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    for token in (
        "display: grid;",
        "grid-template-columns: minmax(0, 1fr) 12px;",
        "column-gap: 8px;",
        "align-items: center;",
    ):
        assert token in selector_rule

    chevron_selector = (
        ".agent-model-trigger .browser-picker-trigger-chevron,\n"
        ".agent-effort-trigger .browser-picker-trigger-chevron {"
    )
    chevron_start = stylesheet.index(chevron_selector)
    chevron_rule = stylesheet[chevron_start:stylesheet.index("\n}", chevron_start)]
    assert "justify-self: end;" in chevron_rule


def test_agent_effort_trigger_uses_fifteen_pixel_type_token_without_wrapping() -> None:
    """Keep the visible ChatGPT effort label readable at every viewport width."""
    stylesheet = _stylesheet()
    selector = ".agent-effort-trigger .trade-strategy-trigger-label {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "font-size: var(--font-size-5);" in selector_rule
    assert "padding-inline-end: 6px;" in selector_rule
    assert "white-space: nowrap;" in selector_rule






def test_visible_chatgpt_effort_uses_a_two_row_compact_composer_footer() -> None:
    """Keep the 15px effort control and submit action inside narrow ChatGPT composers."""
    stylesheet = _stylesheet()
    selector = ".agent-composer-footer:has(.agent-effort-controls:not([hidden])) {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    for token in (
        "display: grid;",
        "grid-template-columns: minmax(0, 1fr) auto;",
        "gap: 8px 12px;",
    ):
        assert token in selector_rule


def test_agent_prompt_uses_the_dedicated_sixteen_pixel_type_token() -> None:
    """Keep the Agent question field at the requested 16px size."""
    stylesheet = _stylesheet()

    assert "--font-agent-prompt: 16px;" in stylesheet
    prompt_start = stylesheet.index(".agent-prompt-input {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]
    assert "font-size: var(--font-agent-prompt);" in prompt_rule


def test_agent_composer_uses_a_two_line_regular_weight_prompt_with_a_standard_toggle() -> None:
    """Keep the Agent question field compact until its shared control expands it."""
    stylesheet = _stylesheet()
    prompt_start = stylesheet.index(".agent-prompt-input {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]
    toggle_start = stylesheet.index(
        ".browser-session-message-toggle.agent-composer-overflow-toggle {"
    )
    toggle_rule = stylesheet[toggle_start:stylesheet.index("\n}", toggle_start)]
    pagination_start = stylesheet.index(".browser-pagination.agent-response-pagination {")
    pagination_rule = stylesheet[pagination_start:stylesheet.index("\n}", pagination_start)]

    assert "--font-weight-regular: 400;" in stylesheet
    for token in (
        "min-height: 0;",
        "max-height: min(360px, 45svh);",
        "resize: none;",
        "font-weight: var(--font-weight-regular);",
    ):
        assert token in prompt_rule
    for token in (
        "position: absolute;",
        "top: 12px;",
        "right: 12px;",
        "z-index: var(--layer-control-affordance);",
        "margin: 0;",
    ):
        assert token in toggle_rule
    for token in (
        "left: 50%;",
        "padding: 4px;",
        "border: var(--frosted-glass-border);",
        "background: var(--frosted-glass-background);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
    ):
        assert token in pagination_rule


def test_agent_composer_uses_one_frosted_surface_and_an_invisible_vertical_scrollbar() -> None:
    """Keep the Composer shell frosted while the prompt area stays immersive and scrollable."""
    stylesheet = _stylesheet()

    shell_start = stylesheet.index(".agent-composer-shell {")
    shell_rule = stylesheet[shell_start:stylesheet.index("\n}", shell_start)]
    prompt_start = stylesheet.index(".agent-prompt-input {")
    prompt_rule = stylesheet[prompt_start:stylesheet.index("\n}", prompt_start)]
    input_state_selector = ".agent-composer-shell .agent-prompt-input,"
    input_state_start = stylesheet.index(input_state_selector)
    input_state_rule = stylesheet[
        input_state_start:stylesheet.index("\n}", input_state_start)
    ]
    scrollbar_selector = ".agent-composer-shell .agent-prompt-input::-webkit-scrollbar {"
    scrollbar_start = stylesheet.index(scrollbar_selector)
    scrollbar_rule = stylesheet[scrollbar_start:stylesheet.index("\n}", scrollbar_start)]

    for token in (
        "position: relative;",
        "border: var(--frosted-glass-border);",
        "background: var(--frosted-glass-background);",
        "box-shadow: var(--frosted-glass-shadow);",
        "backdrop-filter: var(--frosted-glass-blur);",
        "-webkit-backdrop-filter: var(--frosted-glass-blur);",
    ):
        assert token in shell_rule
    for token in (
        "border: 0;",
        "background: transparent;",
        "overflow-y: auto;",
        "scrollbar-width: none;",
        "-ms-overflow-style: none;",
    ):
        assert token in prompt_rule
    for token in (
        "border: 0;",
        "background: transparent;",
        "box-shadow: none;",
        "outline: none;",
    ):
        assert token in input_state_rule
    assert "var(--frosted-glass" not in prompt_rule
    assert "width: 0;" in scrollbar_rule
    assert "height: 0;" in scrollbar_rule


def test_agent_summary_rail_does_not_retain_redundant_readiness_copy() -> None:
    """Keep the Agent title rail focused on its heading and remove stale status CSS."""
    stylesheet = _stylesheet()

    assert ".agent-summary-card > .agent-readiness" not in stylesheet
    assert ".agent-readiness-dot" not in stylesheet


def test_agent_response_toolbar_owns_the_compact_lifecycle_status() -> None:
    """Keep Agent lifecycle feedback in the response toolbar beside the handoff action."""
    stylesheet = _stylesheet()
    toolbar_start = stylesheet.index(".agent-response-toolbar {\n    justify-content: space-between;")
    toolbar_rule = stylesheet[toolbar_start:stylesheet.index("\n}", toolbar_start)]
    status_start = stylesheet.index(".agent-response-status {\n")
    status_rule = stylesheet[status_start:stylesheet.index("\n}", status_start)]

    assert "gap: 12px;" in toolbar_rule
    assert "min-width: 0;" in status_rule
    assert "margin: 0;" in status_rule
    assert "flex: 1 1 auto;" in status_rule
    assert "align-items: flex-start;" in status_rule

    status_copy_start = stylesheet.index(".agent-response-status-copy {")
    status_copy_rule = stylesheet[status_copy_start:stylesheet.index("\n}", status_copy_start)]
    for token in (
        "-webkit-line-clamp: 2;",
        "overflow-wrap: anywhere;",
        "word-break: break-word;",
        "white-space: normal;",
    ):
        assert token in status_copy_rule

    token_metric_start = stylesheet.index(
        ".agent-response-status-copy .workspace-metric-value-major {"
    )
    token_metric_rule = stylesheet[token_metric_start:stylesheet.index("\n}", token_metric_start)]
    assert "font-variant-numeric: tabular-nums;" in token_metric_rule
    assert "white-space: nowrap;" in token_metric_rule

    detail_start = stylesheet.index(".agent-activity-detail {")
    detail_rule = stylesheet[detail_start:stylesheet.index("\n}", detail_start)]
    assert "overflow-wrap: anywhere;" in detail_rule
    assert "white-space: normal;" in detail_rule

    meta_start = stylesheet.index(".agent-activity-meta {")
    meta_rule = stylesheet[meta_start:stylesheet.index("\n}", meta_start)]
    assert "white-space: nowrap;" in meta_rule


def test_agent_composer_triggers_use_the_compact_shared_height_token() -> None:
    """Keep the model and effort controls aligned to the compact 32px rail."""
    stylesheet = _stylesheet()
    selector = ".agent-model-trigger,\n.agent-effort-trigger {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "--agent-composer-control-height: 32px;" in stylesheet
    for token in (
        "height: var(--agent-composer-control-height);",
        "min-height: var(--agent-composer-control-height);",
        "padding: 4px 10px;",
    ):
        assert token in selector_rule


def test_agent_composer_dropdowns_open_above_the_bottom_composer() -> None:
    """Keep Agent model and effort menus inside the viewport above the Composer."""
    stylesheet = _stylesheet()
    selector = ".agent-model-dropdown,\n.agent-effort-dropdown {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    for token in (
        "top: auto;",
        "bottom: calc(100% + 4px);",
        "left: auto;",
        "right: 0;",
    ):
        assert token in selector_rule


def test_agent_effort_dropdown_keeps_full_labels_inside_the_viewport() -> None:
    """Size live effort menus to their labels while keeping them inside the viewport."""
    stylesheet = _stylesheet()
    selector = ".agent-model-dropdown,\n.agent-effort-dropdown {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
    text_start = stylesheet.index(
        ".agent-model-dropdown .trade-strategy-dropdown-text,\n.agent-effort-dropdown .trade-strategy-dropdown-text {"
    )
    text_rule = stylesheet[text_start:stylesheet.index("\n}", text_start)]

    assert "width: max-content;" in selector_rule
    assert "max-width: min(360px, calc(100vw - 20px));" in selector_rule
    assert "box-sizing: border-box;" in selector_rule
    assert "white-space: normal;" in text_rule
    assert "overflow-wrap: anywhere;" in text_rule


def test_agent_session_list_triggers_use_the_requested_36px_height() -> None:
    """Keep the Recent projects and Project session controls compact and aligned."""
    stylesheet = _stylesheet()
    selector = ".agent-session-list-combobox .agent-combobox-trigger {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "height: var(--control-form-height);" in selector_rule
    assert "min-height: var(--control-form-height);" in selector_rule


def test_agent_doctor_actions_stack_vertically() -> None:
    """Keep recovery actions in one column while allowing their shadows to escape."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".agent-doctor-actions {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "display: grid;" in selector_rule
    assert "grid-template-columns: minmax(0, 1fr);" in selector_rule
    assert "justify-items: start;" in selector_rule
    assert ".agent-doctor-action {\n    width: 100%;" not in stylesheet
    assert ".agent-doctor-action {\n    min-height: 36px;" not in stylesheet


def test_agent_session_lists_open_above_the_sidebar_trigger() -> None:
    """Keep long session menus inside the sidebar viewport near its bottom edge."""
    stylesheet = _stylesheet()
    selector = ".agent-session-list-combobox .agent-session-list-menu {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "top: auto;" in selector_rule
    assert "bottom: calc(100% + 4px);" in selector_rule



def test_agent_session_source_raises_above_the_inline_recent_session_list_when_open() -> None:
    """Keep the source menu hit-testable while the selected recent list remains inline."""
    stylesheet = _stylesheet()
    selector = ".agent-session-mode-combobox {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
    open_selector = ".agent-session-mode-combobox.is-agent-combobox-open {"
    open_start = stylesheet.index(open_selector)
    open_rule = stylesheet[open_start:stylesheet.index("\n}", open_start)]

    assert "z-index: var(--layer-surface-content);" in selector_rule
    assert "z-index: calc(var(--layer-global-popover) + 1);" in open_rule
    upward_start = stylesheet.index(
        ".agent-session-source:has(> .agent-session-detail-field:not([hidden]))\n"
        "    .agent-session-mode-combobox.is-agent-combobox-open",
    )
    upward_rule = stylesheet[upward_start:stylesheet.index("\n}", upward_start)]
    assert "top: auto;" in upward_rule
    assert "bottom: calc(100% + 4px);" in upward_rule


def test_browser_session_status_literal_fields_share_nonbold_left_typography() -> None:
    """Keep Account, Terminal, and detail copy on one non-bold typography contract."""
    stylesheet = _stylesheet()
    selector = (
        ".browser-session-status-literal,\n"
        ".browser-session-status-message[data-role=\"browser-session-message\"] {"
    )
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    for token in (
        "font-family: inherit;",
        "font-size: var(--font-ui-lg);",
        "font-weight: var(--font-weight-regular);",
        "line-height: 1.3;",
        "text-align: left;",
    ):
        assert token in selector_rule

    literal_start = stylesheet.index(".browser-session-status-literal {", selector_start)
    literal_rule = stylesheet[literal_start:stylesheet.index("\n}", literal_start)]
    assert "display: inline-flex;" in literal_rule
    assert "align-items: baseline;" in literal_rule
    assert "gap: 4px;" in literal_rule

    label_start = stylesheet.index(".browser-session-status-field-label {")
    label_rule = stylesheet[label_start:stylesheet.index("\n}", label_start)]
    assert "color: var(--muted);" in label_rule
    assert "white-space: nowrap;" in label_rule

    value_start = stylesheet.index(".browser-session-status-field-value {")
    value_rule = stylesheet[value_start:stylesheet.index("\n}", value_start)]
    assert "color: var(--text);" in value_rule
    assert "overflow-wrap: anywhere;" in value_rule


def test_browser_session_status_uses_the_same_leading_slot_for_loading_and_failure() -> None:
    """Keep loading and failure indicators aligned with the terminal permission label."""
    stylesheet = _stylesheet()

    spinner_start = stylesheet.index(".browser-session-status-spinner {")
    spinner_rule = stylesheet[spinner_start:stylesheet.index("\n}", spinner_start)]
    assert "--loading-spinner-size: var(--browser-session-status-checkmark-size);" in spinner_rule

    error_start = stylesheet.index('.browser-session-status-checkmark[data-status-state="error"] {')
    error_rule = stylesheet[error_start:stylesheet.index("\n}", error_start)]
    assert "background-color: var(--theme-error);" in error_rule
    assert 'mask: url("/static/images/xmark.circle.fill.svg") center/contain no-repeat;' in error_rule
    assert '-webkit-mask: url("/static/images/xmark.circle.fill.svg") center/contain no-repeat;' in error_rule

    directory_error_start = stylesheet.index(".settings-directory-status.field-status--error::before {")
    directory_error_rule = stylesheet[
        directory_error_start:stylesheet.index("\n}", directory_error_start)
    ]
    assert 'mask: url("/static/images/xmark.circle.fill.svg") center/contain no-repeat;' in directory_error_rule
    assert '-webkit-mask: url("/static/images/xmark.circle.fill.svg") center/contain no-repeat;' in directory_error_rule


def test_agent_compact_status_card_has_no_border() -> None:
    """Keep the compact Agent status card borderless while preserving its surface."""
    stylesheet = _stylesheet()

    card_start = stylesheet.index(".browser-session-status-card-compact {")
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    assert "border-width: 0;" in card_rule


def test_agent_status_card_reuses_cache_surface_spacing() -> None:
    """Reuse the Cache card surface while retaining Agent row alignment."""
    stylesheet = _stylesheet()

    root_start = stylesheet.index("#agent_runtime_form {")
    root_rule = stylesheet[root_start:stylesheet.index("\n}", root_start)]
    assert "--agent-status-card-padding-block" not in root_rule
    assert "--agent-status-row-gap: 2px;" in root_rule

    card_start = stylesheet.index(
        "#agent_runtime_form .browser-session-status-card {"
    )
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    assert "padding: 12px;" in card_rule
    assert "border-width: 0;" in card_rule

    copy_start = stylesheet.index("#agent_runtime_form .browser-session-status-copy {")
    copy_rule = stylesheet[copy_start:stylesheet.index("\n}", copy_start)]
    assert (
        "--browser-session-status-item-gap: var(--agent-status-row-gap);"
        in copy_rule
    )

    rows_start = stylesheet.index(
        "#agent_runtime_form .browser-session-status-card-compact "
        ".browser-session-status-item,"
    )
    rows_rule = stylesheet[rows_start:stylesheet.index("\n}", rows_start)]
    assert "gap: var(--agent-status-row-gap);" in rows_rule

    terminal_start = stylesheet.index(
        "#agent_runtime_form .browser-session-status-card-compact "
        ".agent-terminal-execution-status {",
        stylesheet.index("\n}", rows_start) + 2,
    )
    terminal_rule = stylesheet[
        terminal_start:stylesheet.index("\n}", terminal_start)
    ]
    assert "min-height: var(--agent-sidebar-icon-slot);" in terminal_rule


def test_cache_browser_session_status_card_has_no_border() -> None:
    """Keep the Cache browser-session status card borderless without changing its surface."""
    stylesheet = _stylesheet()

    card_start = stylesheet.index(".browser-session-panel .browser-session-status-card {")
    card_rule = stylesheet[card_start:stylesheet.index("\n}", card_start)]
    assert "border-width: 0;" in card_rule


def test_browser_session_message_time_uses_explicit_two_line_layout() -> None:
    """Keep detail-table message timestamps split into date and clock rows at every width."""
    stylesheet = _stylesheet()

    time_start = stylesheet.index(
        ".browser-session-table time.browser-session-message-time {"
    )
    time_rule = stylesheet[time_start:stylesheet.index("\n}", time_start)]
    span_start = stylesheet.index(".browser-session-message-time > span {")
    span_rule = stylesheet[span_start:stylesheet.index("\n}", span_start)]

    for token in ("display: inline-grid;", "gap: 2px;", "white-space: normal;"):
        assert token in time_rule
    for token in ("display: block;", "white-space: nowrap;"):
        assert token in span_rule


def test_agent_runtime_labels_use_the_sidebar_label_type_contract() -> None:
    """Keep Agent runtime labels at 15px with medium emphasis only where requested."""
    stylesheet = _stylesheet()

    label_start = stylesheet.index(".agent-runtime-form .field > .field-label {")
    label_rule = stylesheet[label_start:stylesheet.index("\n}", label_start)]
    assert "font-size: var(--font-ui-lg);" in label_rule

    project_selector = ".agent-runtime-form > label.field > .field-label {"
    project_start = stylesheet.index(project_selector)
    project_rule = stylesheet[project_start:stylesheet.index("\n}", project_start)]
    assert "font-weight: var(--font-weight-medium);" in project_rule

    browser_selector = ".agent-runtime-form .agent-connect-fields > .field[data-agent-browser-mode-field] > .field-label {"
    browser_start = stylesheet.index(browser_selector)
    browser_rule = stylesheet[browser_start:stylesheet.index("\n}", browser_start)]
    assert "font-weight: var(--font-weight-regular);" in browser_rule
    assert "font-weight: var(--font-weight-medium);" not in browser_rule


def test_path_inputs_prefer_trailing_directories_when_narrow() -> None:
    """Keep the useful end of every long path visible in its input."""
    stylesheet = _stylesheet()
    selector_start = stylesheet.index(".path-display-input {")
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "direction: rtl;" in selector_rule
    assert "text-align: left;" in selector_rule
    assert "text-overflow: ellipsis;" in selector_rule


def test_agent_response_pagination_keeps_spatial_effects_unclipped() -> None:
    """Keep the answer scrollable while allowing pagination motion to escape its shell."""
    stylesheet = _stylesheet()

    for selector in (".agent-workspace-grid {", ".agent-task-card {", "\n.agent-response-card {", ".agent-response-output {"):
        selector_start = stylesheet.index(selector) + (1 if selector.startswith("\n") else 0)
        selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]
        assert "overflow: visible;" in selector_rule

    pagination_start = stylesheet.index(".agent-response-pagination {")
    pagination_rule = stylesheet[pagination_start:stylesheet.index("\n}", pagination_start)]
    assert "position: absolute;" in pagination_rule
    assert "z-index: var(--layer-control-affordance);" in pagination_rule
    assert "overflow: visible;" in pagination_rule

    answer_start = stylesheet.index(".agent-response-answer {")
    answer_rule = stylesheet[answer_start:stylesheet.index("\n}", answer_start)]
    assert "overflow-x: hidden;" in answer_rule
    assert "overflow-y: auto;" in answer_rule


def test_agent_doctor_actions_keep_spatial_effects_unclipped() -> None:
    """Keep the warning disclosure and recovery effects visible outside its boundary."""
    stylesheet = _stylesheet()

    panel_start = stylesheet.index(".agent-doctor-panel {")
    panel_rule = stylesheet[panel_start:stylesheet.index("\n}", panel_start)]
    summary_start = stylesheet.index(".agent-doctor-panel > summary {")
    summary_rule = stylesheet[summary_start:stylesheet.index("\n}", summary_start)]
    focus_start = stylesheet.index(".agent-doctor-panel > summary:focus-visible {")
    focus_rule = stylesheet[focus_start:stylesheet.index("\n}", focus_start)]
    icon_start = stylesheet.index(".agent-doctor-panel > summary::after {")
    icon_rule = stylesheet[icon_start:stylesheet.index("\n}", icon_start)]
    open_icon_start = stylesheet.index(".agent-doctor-panel[open] > summary::after {")
    open_icon_rule = stylesheet[
        open_icon_start:stylesheet.index("\n}", open_icon_start)
    ]
    events_start = stylesheet.index(".agent-doctor-events {")
    events_rule = stylesheet[events_start:stylesheet.index("\n}", events_start)]

    assert "border: 1px solid var(--theme-warning);" in panel_rule
    assert "background: var(--theme-warning-translucent);" in panel_rule
    assert "box-shadow: inset 0 1px 0 var(--theme-glass-highlight);" in panel_rule
    assert "overflow: visible;" in panel_rule
    assert "color: var(--theme-warning-text);" in summary_rule
    assert "grid-template-columns: minmax(0, 1fr) auto var(--collapse-icon-size);" in summary_rule
    assert "mask: var(--collapse-icon-closed) center/contain no-repeat;" in icon_rule
    assert "transform: rotate(var(--collapse-icon-closed-rotation));" in icon_rule
    assert "mask-image: var(--collapse-icon-open);" in open_icon_rule
    assert "transform: rotate(var(--collapse-icon-open-rotation));" in open_icon_rule
    assert "--agent-doctor-collapse-icon" not in stylesheet
    assert "outline: 2px solid var(--accent-text);" in focus_rule
    assert "overflow-y: auto;" in events_rule


def test_agent_response_copy_uses_the_global_action_rail_without_consuming_scroll_space() -> None:
    """Keep the answer copy control aligned to the global rail and out of answer text flow."""
    stylesheet = _stylesheet()

    answer_start = stylesheet.index(".agent-response-answer {")
    answer_rule = stylesheet[answer_start:stylesheet.index("\n}", answer_start)]
    content_start = stylesheet.index(".agent-response-answer-content {")
    content_rule = stylesheet[content_start:stylesheet.index("\n}", content_start)]
    copy_start = stylesheet.index(".agent-response-copy {")
    copy_rule = stylesheet[copy_start:stylesheet.index("\n}", copy_start)]

    shell_start = stylesheet.index(".agent-response-answer-shell {")
    shell_rule = stylesheet[shell_start:stylesheet.index("\n}", shell_start)]
    assert "position: relative;" in shell_rule
    assert "margin-inline-end: calc(-1 * var(--agent-action-rail-bleed));" in shell_rule
    assert "overflow-x: hidden;" in answer_rule
    assert "overflow-y: auto;" in answer_rule
    assert "max-height:" not in answer_rule
    assert "var(--settings-round-icon-button-size) + var(--layout-edge-gap)" in answer_rule
    assert "display: flow-root;" in content_rule
    for declaration in (
        "position: absolute;",
        "top: 12px;",
        "right: 0;",
        "z-index: var(--layer-control-affordance);",
    ):
        assert declaration in copy_rule
    assert ".agent-response-copy-feedback {" in stylesheet
    assert ".agent-response-copy.is-copied .agent-response-copy-icon {" in stylesheet


def test_agent_response_toolbar_stays_inside_the_content_edge() -> None:
    """Keep the frosted response toolbar inside the workspace content edge."""
    stylesheet = _stylesheet()

    toolbar_start = stylesheet.index(
        ".agent-response-toolbar {\n    justify-content: space-between;"
    )
    toolbar_rule = stylesheet[toolbar_start:stylesheet.index("\n}", toolbar_start)]
    question_header_start = stylesheet.index(".agent-response-question-header.browser-session-table-message-shell {")
    question_header_rule = stylesheet[
        question_header_start:stylesheet.index("\n}", question_header_start)
    ]
    rail_bleed = "margin-inline-end: calc(-1 * var(--agent-action-rail-bleed));"

    assert "margin-inline-end: 0;" in toolbar_rule
    assert rail_bleed not in toolbar_rule
    assert rail_bleed in question_header_rule


def test_agent_response_toolbar_has_no_frosted_base_material() -> None:
    """Keep Agent lifecycle activity integrated with the workspace background."""
    stylesheet = _stylesheet()
    toolbar_start = stylesheet.rindex(".agent-response-toolbar {")
    toolbar_rule = stylesheet[toolbar_start:stylesheet.index("\n}", toolbar_start)]
    root_start = stylesheet.index(":root {")
    root_rule = stylesheet[root_start:stylesheet.index("\n}", root_start)]
    activity_start = stylesheet.rindex(
        ".agent-response-toolbar > .agent-activity-panel {"
    )
    activity_rule = stylesheet[activity_start:stylesheet.index("\n}", activity_start)]

    for declaration in (
        "padding: var(--agent-response-toolbar-padding);",
        "border: 0;",
        "border-radius: 0;",
        "background: transparent;",
        "box-shadow: none;",
        "backdrop-filter: none;",
        "-webkit-backdrop-filter: none;",
    ):
        assert declaration in toolbar_rule
    assert "--agent-response-toolbar-padding: 0px;" in root_rule
    for declaration in (
        "border: 0;",
        "border-radius: 0;",
        "background: transparent;",
        "box-shadow: none;",
        "backdrop-filter: none;",
        "-webkit-backdrop-filter: none;",
    ):
        assert declaration in activity_rule

    action_start = stylesheet.index(
        ".agent-response-toolbar > .agent-conversation-link {", toolbar_start
    )
    action_rule = stylesheet[action_start:stylesheet.index("\n}", action_start)]
    assert "inset-inline-end: calc(0px - var(--layout-glass-border-width));" in action_rule
    assert (
        "0px - var(--agent-response-toolbar-padding) - var(--layout-glass-border-width)"
        in action_rule
    )
    responsive_action = (
        "@media (max-width: 600px) {\n"
        "    .agent-response-toolbar > .agent-conversation-link {\n"
        "        inset-inline-end: 0;\n"
        "        margin-inline-end: 0;"
    )
    assert responsive_action in stylesheet


def test_agent_current_project_name_uses_requested_type_size() -> None:
    """Keep the combined Current project label readable and wrappable."""
    stylesheet = _stylesheet()
    selector = ".agent-runtime-form > label.field > .field-label.agent-project-label {"
    selector_start = stylesheet.index(selector)
    selector_rule = stylesheet[selector_start:stylesheet.index("\n}", selector_start)]

    assert "overflow-wrap: anywhere;" in selector_rule
    assert "white-space: normal;" in selector_rule
    name_selector = (
        ".agent-runtime-form > label.field > .field-label.agent-project-label "
        "[data-agent-project-name] {"
    )
    name_selector_start = stylesheet.index(name_selector)
    name_selector_rule = stylesheet[name_selector_start:stylesheet.index("\n}", name_selector_start)]
    assert "font-size: 17px;" in name_selector_rule


def test_agent_response_question_and_answer_use_requested_type_sizes() -> None:
    """Keep the Agent question heading at 17px and the answer container at 15px."""
    stylesheet = _stylesheet()

    question_start = stylesheet.index(".agent-response-question {")
    question_rule = stylesheet[question_start:stylesheet.index("\n}", question_start)]
    answer_start = stylesheet.index(".agent-response-answer {")
    answer_rule = stylesheet[answer_start:stylesheet.index("\n}", answer_start)]
    heading_start = stylesheet.index(".agent-response-output h1,")
    heading_rule = stylesheet[heading_start:stylesheet.index("\n}", heading_start) + 2]
    subheading_start = stylesheet.index(".agent-response-output h4,")
    subheading_rule = stylesheet[subheading_start:stylesheet.index("\n}", subheading_start)]

    assert "font-size: 17px;" in question_rule
    assert "font-weight: var(--font-weight-medium);" in question_rule
    assert "font-weight: var(--font-weight-semibold);" not in question_rule
    assert "font-size: var(--font-card-title);" not in question_rule
    assert "font-size: var(--font-size-5);" in answer_rule
    assert ".agent-response-output h3" not in heading_rule
    assert ".agent-response-output h3" not in subheading_rule


def test_agent_answer_markdown_uses_provider_aligned_rich_text_geometry() -> None:
    """Keep Agent-only Markdown hierarchy, citations, and tables legible at every width."""
    stylesheet = _stylesheet()

    generic_heading_start = stylesheet.index(".browser-media-prompt-markdown h1,")
    heading_start = stylesheet.index(".agent-response-answer-content h3 {")
    heading_rule = stylesheet[heading_start:stylesheet.index("\n}", heading_start)]
    strong_start = stylesheet.index(".agent-response-answer-content strong {")
    strong_rule = stylesheet[strong_start:stylesheet.index("\n}", strong_start)]
    paragraph_start = stylesheet.index(".agent-response-answer-content p {")
    paragraph_rule = stylesheet[paragraph_start:stylesheet.index("\n}", paragraph_start)]
    list_start = stylesheet.index(
        ".agent-response-answer-content ul,\n.agent-response-answer-content ol {"
    )
    list_rule = stylesheet[list_start:stylesheet.index("\n}", list_start)]
    item_start = stylesheet.index(".agent-response-answer-content li {")
    item_rule = stylesheet[item_start:stylesheet.index("\n}", item_start)]

    assert heading_start > generic_heading_start
    for declaration in (
        "margin: 30px 0 10px;",
        "font-size: 20px;",
        "font-weight: var(--font-weight-semibold);",
        "line-height: 1.4;",
    ):
        assert declaration in heading_rule
    assert "font-weight: var(--font-weight-semibold);" in strong_rule
    assert "margin: 0 0 15px;" in paragraph_rule
    assert "line-height: 1.5;" in paragraph_rule
    assert "margin: 7.5px 0 15px;" in list_rule
    assert "padding-left: 20px;" in list_rule
    assert "line-height: 1.5;" in item_rule

    citation_start = stylesheet.index(
        ".agent-response-answer-content .agent-inline-citation {"
    )
    citation_rule = stylesheet[citation_start:stylesheet.index("\n}", citation_start)]
    for declaration in (
        "display: inline-flex;",
        "margin-inline-start: 4px;",
        "padding: 3px 8px;",
        "border-radius: var(--radius-pill);",
        "background: var(--glass-chip-background);",
        "font-size: var(--font-size-3);",
        "font-weight: var(--font-weight-medium);",
        "white-space: nowrap;",
    ):
        assert declaration in citation_rule
    assert ".agent-response-answer-content a.agent-inline-citation:hover {" in stylesheet
    assert ".agent-response-answer-content a.agent-inline-citation:focus-visible {" in stylesheet
    assert ".agent-response-answer-content .agent-inline-citation--unresolved {" in stylesheet

    table_shell_start = stylesheet.index(
        ".agent-response-answer-content .agent-markdown-table-shell,"
    )
    table_shell_rule = stylesheet[
        table_shell_start:stylesheet.index("\n}", table_shell_start)
    ]
    assert ".browser-chat-message-content .agent-markdown-table-shell {" in table_shell_rule
    for declaration in (
        "box-sizing: border-box;",
        "width: 100%;",
        "min-width: 0;",
        "max-width: 100%;",
        "overflow-x: auto;",
        "overflow-y: hidden;",
        "border: 1px solid var(--theme-glass-border);",
        "border-radius: var(--radius-panel);",
        "background: var(--glass-surface-background-strong);",
    ):
        assert declaration in table_shell_rule

    table_start = stylesheet.index(
        ".agent-response-answer-content .agent-markdown-table-shell table,"
    )
    table_rule = stylesheet[table_start:stylesheet.index("\n}", table_start)]
    assert ".browser-chat-message-content .agent-markdown-table-shell table {" in table_rule
    assert "width: max-content;" in table_rule
    assert "min-width: 100%;" in table_rule
    assert "max-width: none;" in table_rule
    assert "table-layout: auto;" in table_rule
    assert "font-size: var(--font-size-3);" in table_rule

    cells_start = stylesheet.index(
        ".agent-response-answer-content .agent-markdown-table-shell th,"
    )
    cells_rule = stylesheet[cells_start:stylesheet.index("\n}", cells_start)]
    assert "min-width: 140px;" in cells_rule
    assert "padding: 8px 10px;" in cells_rule
    assert "overflow-wrap: anywhere;" in cells_rule
    assert (
        ".browser-chat-message-content .agent-markdown-table-shell "
        "tbody tr:not(:last-child) td {"
    ) in stylesheet


def test_agent_response_code_blocks_wrap_long_lines() -> None:
    """Keep long rendered Agent code blocks within the answer column."""
    stylesheet = _stylesheet()

    pre_start = stylesheet.index(".agent-response-answer-content pre {")
    pre_rule = stylesheet[pre_start:stylesheet.index("\n}", pre_start)]
    code_start = stylesheet.index(".agent-response-answer-content pre code {")
    code_rule = stylesheet[code_start:stylesheet.index("\n}", code_start)]

    for token in (
        "white-space: pre-wrap;",
        "overflow-wrap: anywhere;",
        "word-break: break-word;",
    ):
        assert token in pre_rule
    for token in (
        "white-space: inherit;",
        "overflow-wrap: inherit;",
        "word-break: inherit;",
    ):
        assert token in code_rule


def test_agent_response_header_and_answer_pin_the_composer() -> None:
    """Keep both response regions independently scrollable without moving the composer."""
    stylesheet = _stylesheet()

    toolbar_start = stylesheet.index(
        ".agent-response-toolbar {\n    justify-content: space-between;"
    )
    toolbar_rule = stylesheet[toolbar_start:stylesheet.index("\n}", toolbar_start)]
    header_start = stylesheet.index(".agent-response-question-header.browser-session-table-message-shell {")
    header_rule = stylesheet[header_start:stylesheet.index("\n}", header_start)]
    answer_start = stylesheet.index(".agent-response-answer {")
    answer_rule = stylesheet[answer_start:stylesheet.index("\n}", answer_start)]
    composer_start = stylesheet.rfind(".agent-task-card > .agent-prompt-form {")
    composer_rule = stylesheet[composer_start:stylesheet.index("\n}", composer_start)]

    scroll_start = stylesheet.index(".agent-response-question {")
    scroll_rule = stylesheet[scroll_start:stylesheet.index("\n}", scroll_start)]
    for rule in (scroll_rule, answer_rule):
        assert "overflow-y: auto;" in rule or "overflow: auto;" in rule
        assert "scrollbar-gutter: stable;" in rule
        assert "overscroll-behavior: contain;" in rule
    for declaration in (
        "box-sizing: border-box;",
        "flex: 0 0 auto;",
    ):
        assert declaration in toolbar_rule
    assert "box-sizing: border-box;" in header_rule
    assert "flex: 0 1 auto;" in header_rule
    assert "min-height: var(--settings-round-icon-button-size);" in toolbar_rule
    assert "min-height: calc(var(--settings-round-icon-button-size) + 12px);" in header_rule
    assert "overflow-anchor: none;" in answer_rule
    assert "position: relative;" in composer_rule
    assert "align-self: end;" in composer_rule
    assert "grid-area: 2 / 1;" in composer_rule


def test_agent_doctor_technical_details_are_subtle_and_vertically_scrollable() -> None:
    """Keep long Agent tracebacks inside Doctor without a separate alarm panel."""
    stylesheet = _stylesheet()

    record_start = stylesheet.index(".agent-doctor-technical {")
    record_rule = stylesheet[record_start:stylesheet.index("\n}", record_start)]
    scroll_start = stylesheet.index(".agent-doctor-technical-scroll {")
    scroll_rule = stylesheet[scroll_start:stylesheet.index("\n}", scroll_start)]
    content_start = stylesheet.index(".agent-doctor-technical-content {")
    content_rule = stylesheet[content_start:stylesheet.index("\n}", content_start)]

    assert "border-top:" in record_rule
    assert "max-height: min(16rem, 32svh);" in scroll_rule
    assert "overflow-y: auto;" in scroll_rule
    assert "overscroll-behavior: contain;" in scroll_rule
    assert "white-space: pre-wrap;" in content_rule
    assert "overflow-wrap: anywhere;" in content_rule


def test_agent_activity_expansion_uses_shared_gel_motion() -> None:
    """Keep Activity expansion on the shared soft-body motion contract."""
    stylesheet = _stylesheet()
    activity_rule_start = stylesheet.index(".agent-activity-panel[open] > .agent-activity-list {")
    activity_rule = stylesheet[activity_rule_start:stylesheet.index("\n}", activity_rule_start)]

    for token in (
        "animation: agent-activity-gel-open var(--motion-duration-emphasized) var(--motion-bouncy) both;",
        "transform-origin: top center;",
        "will-change: transform, opacity;",
    ):
        assert token in activity_rule

    keyframes_start = stylesheet.index("@keyframes agent-activity-gel-open {")
    keyframes = stylesheet[keyframes_start:stylesheet.index("\n}\n\n@media", keyframes_start)]
    for token in (
        "transform: translate3d(0, -6px, 0) scale3d(0.985, 0.94, 1);",
        "transform: translate3d(0, 0, 0) scale3d(1, 1, 1);",
        "filter: saturate(82%);",
        "filter: saturate(100%);",
    ):
        assert token in keyframes
    assert "translate3d(0, 2px, 0)" not in keyframes
    assert "saturate(108%)" not in keyframes


def test_agent_sidebar_primary_comboboxes_use_the_compact_form_height() -> None:
    """Keep Tunnel project, Web service, and Session source on the shared 36px rail."""
    stylesheet = _stylesheet()
    selector = (
        ".agent-tunnel-project-combobox .agent-combobox-trigger,\n"
        ".agent-platform-combobox .agent-combobox-trigger,\n"
        ".agent-session-mode-combobox .agent-combobox-trigger {"
    )
    start = stylesheet.index(selector)
    rule = stylesheet[start:stylesheet.index("\n}", start)]

    for token in (
        "height: var(--control-form-height);",
        "min-height: var(--control-form-height);",
        "padding-block: 3px;",
    ):
        assert token in rule


def test_circular_icon_button_has_canonical_tokens_and_real_consumers() -> None:
    stylesheet = _stylesheet()
    browser_template = (
        Path(__file__).parents[1] / "app/web/templates/browser.html"
    ).read_text(encoding="utf-8")
    style_token_template = (
        Path(__file__).parents[1] / "app/web/templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")

    for token in (
        "--circular-icon-button-size: 32px;",
        "--circular-icon-button-icon-size: 18px;",
        "--circular-icon-button-hit-size: 44px;",
        "--circular-icon-button-material: var(--frosted-glass-background);",
        "--circular-icon-button-background: var(--circular-icon-button-material);",
        "--circular-icon-button-border: var(--frosted-glass-border);",
        "--settings-round-icon-button-size: var(--circular-icon-button-size);",
        ".circular-icon-button,",
    ):
        assert token in stylesheet
    assert ".style-token-page .circular-icon-button," not in stylesheet
    assert "--circular-icon-button-size: 44px;" not in stylesheet
    assert 'class="circular-icon-button settings-round-icon-button style-token-round-icon-demo"' in style_token_template
    assert 'class="circular-icon-button sidebar-toggle"' in browser_template
    assert 'class="circular-icon-button browser-media-round-action browser-media-source-link"' in browser_template

    for invariant in (
        "--sidebar-toggle-center-offset: calc(var(--layout-global-anchor-top) + (var(--settings-round-icon-button-size) / 2));",
        "--layout-global-action-inline-size: var(--settings-round-icon-button-size);",
        "--workspace-title-rail-control-height: var(--settings-round-icon-button-size);",
        "--workspace-title-rail-collapsed-pad-inline-start: calc(var(--settings-round-icon-button-size) + 22px);",
        "--workspace-modal-close-size: 24px;",
        "--workspace-modal-icon-size: 36px;",
        "--process-list-marker-size: 32px;",
    ):
        assert invariant in stylesheet
    title_start = stylesheet.index(
        "#workspace_panel .settings-workspace-header.settings-shell-style-tokens:first-child > .settings-summary-card {"
    )
    title_rule = stylesheet[title_start:stylesheet.index("\n}", title_start)]
    assert "height: var(--workspace-title-rail-height);" in title_rule
    assert "height: 46px;" not in title_rule
    coarse_start = stylesheet.index("@media (hover: none) and (pointer: coarse) {")
    coarse_rule = stylesheet[coarse_start:stylesheet.index("\n@media (prefers-color-scheme: dark)", coarse_start)]
    assert "width: var(--circular-icon-button-size);" in coarse_rule
    assert "height: var(--circular-icon-button-size);" in coarse_rule
    assert "width: 44px;" not in coarse_rule
    assert "height: 44px;" not in coarse_rule
    assert ".page > .sidebar-toggle::before," in coarse_rule
    assert "#global_theme_toggle::before" in coarse_rule
    assert "width: var(--circular-icon-button-hit-size);" in coarse_rule
    assert "height: var(--circular-icon-button-hit-size);" in coarse_rule
    assert "transform: translate(-50%, -50%);" in coarse_rule


def test_pagination_hover_and_focus_share_accent_color_and_motion_tokens() -> None:
    stylesheet = _stylesheet()
    assert "--local-store-pagination-button-color: var(--theme-text);" in stylesheet
    assert "--local-store-pagination-button-color-hover: var(--accent-text);" in stylesheet
    hover_start = stylesheet.index(
        ".browser-pagination .local-store-page-button:not(.is-active):not(.local-store-page-placeholder):hover,"
    )
    hover_rule = stylesheet[hover_start:stylesheet.index("\n}", hover_start)]
    assert ":focus-visible" in hover_rule
    assert "color: var(--local-store-pagination-button-color-hover);" in hover_rule
    assert "transition: transform var(--local-store-pagination-motion-duration)" in stylesheet
    assert "@media (prefers-reduced-motion: reduce)" in stylesheet


def test_scrollable_table_uses_canonical_direct_child_structure() -> None:
    template = (
        Path(__file__).parents[1] / "app/web/templates/browser.html"
    ).read_text(encoding="utf-8")
    style_token_template = (
        Path(__file__).parents[1] / "app/web/templates/settings_style_tokens.html"
    ).read_text(encoding="utf-8")
    controller = (
        Path(__file__).parents[1] / "app/web/static/scrollable-data-table.js"
    ).read_text(encoding="utf-8")

    assert template.count("scrollable-data-table-shell local-store-pagination-host") >= 3
    assert template.count("data-table-header") >= 3
    assert template.count("data-table-scroll") >= 3
    assert template.count("data-table-body") >= 3
    assert "scrollable-data-table-shell local-store-pagination-host style-token-table-demo-surface" in style_token_template
    for token in (
        'directChild(shell, "table[data-table-header]")',
        'directChild(shell, "[data-table-scroll]")',
        'scroll?.querySelector("table[data-table-body]")',
        "scrollbarWidth",
        "ResizeObserver",
    ):
        assert token in controller


def test_numeric_display_is_shared_by_catalog_and_real_metrics() -> None:
    browser_template = (
        Path(__file__).parents[1] / "app/web/templates/browser.html"
    ).read_text(encoding="utf-8")
    cache_components = (
        Path(__file__).parents[1] / "app/web/templates/_cache_page_components.html"
    ).read_text(encoding="utf-8")
    numeric_script = (
        Path(__file__).parents[1] / "app/web/static/numeric-display.js"
    ).read_text(encoding="utf-8")

    assert browser_template.count("data-numeric-display-value=") >= 10
    assert "data-numeric-display-value" in cache_components
    for token in (
        "workspace-metric-value-major",
        "workspace-metric-value-minor",
        "workspace-metric-value-suffix",
        "getNumericDisplayParts",
        "renderNumericDisplayElement",
    ):
        assert token in numeric_script
