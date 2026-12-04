"""Contact identity metadata remains inside the existing compact disclosure.

Code version: v1.3.0-codex.0
"""

from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
import pytest

from app.core.wechat_record_presentation import compact_record_fields
from app.web.presentation import format_wechat_source_clock


class MessageDisclosure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_details = False
        self.in_summary = False
        self.details_open = []
        self.summary = []
        self.metadata = []

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.in_details = True
            self.details_open.append("open" in dict(attrs))
        elif tag == "summary":
            self.in_summary = True

    def handle_endtag(self, tag):
        if tag == "summary":
            self.in_summary = False
        elif tag == "details":
            self.in_details = False

    def handle_data(self, data):
        if self.in_summary:
            self.summary.append(data)
        elif self.in_details:
            self.metadata.append(data)


@pytest.mark.parametrize("status", ["verified", "unresolved", "source_scoped"])
@pytest.mark.parametrize("namespace", ["native_user_name", "unverified_export_field"])
def test_contact_fields_are_escaped_and_do_not_add_a_closed_card_row(status, namespace):
    templates = Path(__file__).resolve().parents[1] / "app" / "web" / "templates"
    environment = Environment(loader=FileSystemLoader(templates), autoescape=True)
    environment.filters["wechat_source_clock"] = format_wechat_source_clock
    context = {
        "kind": "group",
        "account_label": "Synthetic source",
        "account_id": "",
        "identity_status": "Source account unconfirmed",
        "source_label": "Text export",
        "source_file": "Synthetic archive",
        "peer_id": "",
        "sender_id": "",
        "sender_identifier_namespace": namespace,
        "direction": "unknown",
        "timestamp_label": "Unknown time",
        "time_basis": "Unavailable source time",
        "quality_flags": [],
        "provenance": {
            "locator": {
                "member_path": "Synthetic/聊天记录.html",
                "table": "</dd><script>literal source text</script>",
                "literal": "Unselected raw receipt",
            },
            "server_id": None,
            "source_time": None,
        },
        "contact": {"id": "wechat:contact:<synthetic>", "identity_status": status},
    }
    preserved_provenance = deepcopy(context["provenance"])
    context["record_fields"] = compact_record_fields(context["provenance"])
    current = SimpleNamespace(
        messaging=context,
        conversation_title="Synthetic room",
        stable_id="synthetic-room",
    )
    message = SimpleNamespace(
        messaging=context,
        stable_id="synthetic-message",
        author_label="Original source name",
        last_seen_at="",
        content_text="Original text",
    )
    page = SimpleNamespace(
        session_detail=True, current_session=current, items=(message,)
    )
    filters = SimpleNamespace(
        account="", chat_kind="group", sort="newest", session_page=1
    )
    rendered = environment.get_template("_wechat_browser.html").render(
        text_page=page, filters=filters, url_for=lambda *_args, **_kwargs: "/synthetic"
    )
    parsed = MessageDisclosure()
    parsed.feed(rendered)
    assert parsed.details_open == [False]
    assert "Original source name" in "".join(parsed.summary)
    assert "Contact ID" not in "".join(parsed.summary)
    assert "Contact ID" in "".join(parsed.metadata)
    identifier_label = (
        "Original export identifier"
        if namespace == "unverified_export_field"
        else "Sender ID"
    )
    assert identifier_label in "".join(parsed.metadata)
    assert status.replace("_", " ") in "".join(parsed.metadata)
    assert "wechat:contact:&lt;synthetic&gt;" in rendered
    assert "wechat:contact:<synthetic>" not in rendered
    assert "Synthetic/聊天记录.html" in "".join(parsed.metadata)
    assert "\\u804a\\u5929" not in rendered
    assert "&lt;script&gt;literal source text&lt;/script&gt;" in rendered
    assert "<script>literal source text</script>" not in rendered

    assert "Unselected raw receipt" not in rendered
    assert context["provenance"] == preserved_provenance


@pytest.mark.parametrize(
    ("candidate", "sender_id", "author", "viewer", "expected"),
    [
        ("Member <A>", None, "Unknown sender", None, "Probable sender · Member <A>"),
        (None, None, "Unknown sender", None, "Unknown sender"),
        ("Member <A>", "member_b", "Member B", "Verified name", "Verified name"),
        ("Member <A>", None, "Source name", None, "Source name"),
    ],
)
def test_video_sender_evidence_is_labeled_and_never_overrides_known_names(
    candidate, sender_id, author, viewer, expected
):
    templates = Path(__file__).resolve().parents[1] / "app" / "web" / "templates"
    environment = Environment(loader=FileSystemLoader(templates), autoescape=True)
    environment.filters["wechat_source_clock"] = format_wechat_source_clock
    module = environment.get_template("_wechat_browser.html").make_module({
        "text_page": SimpleNamespace(messaging={}, session_detail=False, sessions=[]),
        "wechat_contact_analysis_url": lambda contact, _key: "/verified" if contact else "",
    })
    context = {
        "direction": "received",
        "sender_id": sender_id,
        "viewer_display_name": viewer,
        "contact": {"identity_status": "verified"} if sender_id else {},
        "resource": {"kind": "video", "label": "Video", "status": "metadata_only"},
        "provenance": {"message_type": 43},
    }
    if candidate:
        context["probable_video_sender"] = {"label": candidate}
    message = SimpleNamespace(
        messaging=context, stable_id="video", author_label=author, content_text="Video"
    )
    card = BeautifulSoup(str(module.message_row(message)), "html.parser").article
    speaker = card.find(id=card["aria-labelledby"])
    assert speaker.get_text(strip=True) == expected
    assert speaker.name == ("a" if sender_id else "span")
    assert card.find(attrs={"data-wechat-resource-kind": "video"})
    evidence = card.find("dt", string="Sender evidence")
    if expected.startswith("Probable sender"):
        assert "video metadata" in evidence.find_next_sibling("dd").get_text()
        assert card.find("dt", string="Sender ID").find_next_sibling("dd").get_text() == (
            "Unavailable in source"
        )
        assert not speaker.find(True)
    else:
        assert evidence is None
