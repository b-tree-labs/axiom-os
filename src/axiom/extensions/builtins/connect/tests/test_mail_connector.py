# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Mail connector phase 1 (ADR-303). One test per row MC-01 .. MC-13.

No test opens a socket, reads a vault value, or deletes a message.
Actors here are test principals. No shipped agent is granted a scope.
"""

from __future__ import annotations

import inspect
import logging
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.notifications.channels.email.base import EmailMessage
from axiom.extensions.builtins.notifications.channels.email.gmail import (
    _GMAIL_SEND_ENDPOINT,
    _GOOGLE_TOKEN_ENDPOINT,
)
from axiom.infra import audit_trail
from axiom.infra.skills import SkillContext, SkillRegistry


@pytest.fixture(autouse=True)
def _reset_audit_tails():
    audit_trail._reset_for_tests()
    yield
    audit_trail._reset_for_tests()


class _Resp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = "" if body is None else str(body)

    def json(self):
        return self._body


class RecordingPoster:
    """The Gmail send-test poster, plus GET and PATCH for mailbox reads."""

    def __init__(self, responses=None):
        self._responses = list(responses or [])
        self.calls: list[dict] = []

    def _next(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self._responses:
            status, body = self._responses.pop(0)
            return _Resp(status, body)
        return _Resp(200, {})

    def get(self, url, **kwargs):
        return self._next("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self._next("PUT", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._next("PATCH", url, **kwargs)

    def urls(self):
        return [call["url"] for call in self.calls]


class SpyConnector:
    def __init__(self):
        self.calls: list[str] = []

    def _touch(self, name, account):
        self.calls.append(name)
        from axiom.extensions.builtins.connect.mail import MailItem

        return MailItem(id="m1", account=account, subject="s")

    def list(self, account, actor, **kwargs):
        return (self._touch("list", account),)

    def search(self, account, actor, **kwargs):
        return (self._touch("search", account),)

    def get(self, account, actor, item_id):
        return self._touch("get", account)

    def label(self, account, actor, item_id, **kwargs):
        return self._touch("label", account)

    def mark_read(self, account, actor, item_id):
        return self._touch("mark_read", account)

    def move(self, account, actor, item_id, **kwargs):
        return self._touch("move", account)

    def draft(self, account, actor, **kwargs):
        return self._touch("draft", account)

    def send(self, account, actor, **kwargs):
        return self._touch("send", account)

    def pending_draft(self, account, item_id):
        from axiom.extensions.builtins.connect.mail import MailItem

        if item_id != "approved-draft":
            return None
        return MailItem(id=item_id, account=account, approved=True)


def _ctx(reg, tmp_path, actor):
    return SkillContext(
        registry=reg,
        state_dir=tmp_path,
        logger=logging.getLogger("mail-test"),
        actor=actor,
    )


def test_mc_01_connector_exposes_eight_operations():
    from axiom.extensions.builtins.connect.mail import MailConnector

    for name in ("list", "search", "get", "label", "mark_read", "move", "draft", "send"):
        sig = inspect.signature(getattr(MailConnector, name))
        assert "account" in sig.parameters
        assert "actor" in sig.parameters
    assert not hasattr(MailConnector, "delete")


def test_mc_02_memory_connector_lists_and_drafts_without_sending():
    from axiom.extensions.builtins.connect.mail import MailItem, MemoryMailConnector

    box = MemoryMailConnector()
    box.add(MailItem(
        id="m1", account="acct", subject="Hello there", sender="a@example.com",
        received_at=datetime(2026, 1, 2, tzinfo=UTC),
    ))
    listed = box.list("acct", "@agent-a:test", since=datetime(2026, 1, 1, tzinfo=UTC))
    found = box.search("acct", "@agent-a:test", query="hello")
    assert type(listed[0]) is type(found[0]) is MailItem
    assert listed[0].id == found[0].id == "m1"

    draft = box.draft("acct", "@agent-a:test", subject="note", body="text", to=("b@example.com",))
    assert draft.draft is True
    assert box.sent_items("acct") == ()
    sent = box.send("acct", "@agent-a:test", item_id=draft.id)
    assert sent.draft is False
    assert box.draft_items("acct") == ()
    assert [item.id for item in box.sent_items("acct")] == [sent.id]


def test_mc_03_empty_grant_refuses_all_eight_without_calling_the_connector():
    from axiom.extensions.builtins.connect.mail import Grants, MailService

    spy = SpyConnector()
    service = MailService(grants=Grants(), connector=spy)
    for operation in ("list", "search", "get", "label", "mark_read", "move", "draft", "send"):
        result = service.call(operation, account="acct", actor="@agent-a:test", item_id="m1")
        assert result.ok is False
        assert result.outcome == "refused"
    assert spy.calls == []


def test_mc_04_scopes_are_independent():
    from axiom.extensions.builtins.connect.mail import Grants, MailService

    read = Grants()
    read.allow("@agent-a:test", "acct", ("read",))
    spy = SpyConnector()
    service = MailService(grants=read, connector=spy)
    for operation in ("list", "search", "get"):
        assert service.call(operation, account="acct", actor="@agent-a:test", item_id="m1").ok
    for operation in ("label", "mark_read", "move", "draft", "send"):
        refused = service.call(operation, account="acct", actor="@agent-a:test", item_id="m1")
        assert refused.ok is False
    assert spy.calls == ["list", "search", "get"]

    label = Grants()
    label.allow("@agent-a:test", "acct", ("label",))
    spy = SpyConnector()
    service = MailService(grants=label, connector=spy)
    assert service.call("label", account="acct", actor="@agent-a:test", item_id="m1").ok
    assert service.call("mark_read", account="acct", actor="@agent-a:test", item_id="m1").ok
    assert service.call("send", account="acct", actor="@agent-a:test", item_id="m1").ok is False
    assert spy.calls == ["label", "mark_read"]

    draft_only = Grants()
    draft_only.allow("@agent-a:test", "acct", ("draft",))
    spy = SpyConnector()
    service = MailService(grants=draft_only, connector=spy)
    assert service.call("draft", account="acct", actor="@agent-a:test").ok
    assert service.call("send", account="acct", actor="@agent-a:test").ok is False
    assert spy.calls == ["draft"]

    send_only = Grants()
    send_only.allow("@agent-a:test", "acct", ("send",))
    spy = SpyConnector()
    service = MailService(grants=send_only, connector=spy)
    assert service.call(
        "send", account="acct", actor="@agent-a:test", item_id="approved-draft",
    ).ok
    assert service.call("draft", account="acct", actor="@agent-a:test").ok is False
    assert spy.calls == ["send"]


def test_mc_05_delete_is_not_a_scope_and_the_item_remains():
    from axiom.extensions.builtins.connect.mail import (
        Grants,
        MailItem,
        MailService,
        MemoryMailConnector,
    )

    box = MemoryMailConnector()
    box.add(MailItem(id="m1", account="acct", subject="keep"))
    grants = Grants()
    grants.allow("@agent-a:test", "acct", ("read", "label", "move", "draft", "send"))
    service = MailService(grants=grants, connector=box)
    result = service.call("delete", account="acct", actor="@agent-a:test", item_id="m1")
    assert result.ok is False
    assert result.errors == ("delete is not a scope",)
    assert box.get("acct", "@agent-a:test", "m1").subject == "keep"
    with pytest.raises(ValueError, match="delete is not a scope"):
        grants.allow("@agent-a:test", "acct", ("delete",))


def test_mc_06_account_config_stores_a_vault_reference_and_rejects_a_raw_token():
    from axiom.extensions.builtins.connect.mail import MailAccount

    account = MailAccount.from_mapping({
        "account_id": "acct",
        "provider": "gmail",
        "vault_ref": "vault://mail/acct",
    })
    assert account.vault_ref == "vault://mail/acct"
    assert "token" not in account.__dict__
    for raw in (
        {"account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
         "gmail_access_token": "ya29.raw-token"},
        {"account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
         "client_secret": "secret-value"},
        {"account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
         "password": "hunter2"},
        {"account_id": "acct", "provider": "gmail", "vault_ref": "ya29.raw-token"},
    ):
        with pytest.raises(ValueError):
            MailAccount.from_mapping(raw)


def test_mc_07_gmail_asks_the_resolver_once_and_passes_the_bearer_to_the_poster():
    from axiom.extensions.builtins.connect.mail import GmailMailAdapter, MailAccount

    seen: list[str] = []

    def resolver(ref):
        seen.append(ref)
        return "bearer-from-resolver"

    poster = RecordingPoster()
    account = MailAccount.from_mapping({
        "account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
    })
    adapter = GmailMailAdapter(account, poster=poster, resolver=resolver)
    assert seen == []
    assert poster.calls == []
    adapter.list("acct", "@agent-a:test", query="in:inbox", page_token="p2")
    assert seen == ["vault://mail/acct"]
    assert poster.calls[0]["headers"]["Authorization"] == "Bearer bearer-from-resolver"

    seen.clear()
    poster = RecordingPoster(responses=[(200, {"access_token": "minted-bearer"})])

    def refresh(ref):
        seen.append(ref)
        return {"refresh_token": "refresh-1", "client_id": "client-1", "client_secret": "secret-1"}

    adapter = GmailMailAdapter(account, poster=poster, resolver=refresh)
    adapter.list("acct", "@agent-a:test", query="in:inbox")
    assert seen == ["vault://mail/acct"]
    assert poster.calls[0]["url"] == _GOOGLE_TOKEN_ENDPOINT
    assert poster.calls[1]["headers"]["Authorization"] == "Bearer minted-bearer"


def test_mc_08_gmail_maps_list_modify_draft_and_send():
    from axiom.extensions.builtins.connect.mail import GmailMailAdapter, MailAccount

    account = MailAccount.from_mapping({
        "account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
    })

    def adapter(poster):
        return GmailMailAdapter(account, poster=poster, resolver=lambda ref: "bearer-1")

    poster = RecordingPoster(responses=[(200, {"messages": [{"id": "m1"}]})])
    adapter(poster).list("acct", "@agent-a:test", query="newer_than:1d", page_token="tok")
    assert "/users/me/messages" in poster.calls[0]["url"]
    assert "q=newer_than" in poster.calls[0]["url"] or "q=newer_than%3A1d" in poster.calls[0]["url"]
    assert "pageToken=tok" in poster.calls[0]["url"]
    assert poster.calls[0]["method"] == "GET"

    poster = RecordingPoster()
    adapter(poster).label("acct", "@agent-a:test", "m1", add=("Label_1",), remove=("Label_2",))
    assert poster.calls[0]["url"].endswith("/users/me/messages/m1/modify")
    assert poster.calls[0]["json"]["addLabelIds"] == ["Label_1"]
    assert poster.calls[0]["json"]["removeLabelIds"] == ["Label_2"]

    poster = RecordingPoster()
    adapter(poster).mark_read("acct", "@agent-a:test", "m1")
    assert poster.calls[0]["url"].endswith("/modify")
    assert poster.calls[0]["json"]["removeLabelIds"] == ["UNREAD"]

    poster = RecordingPoster()
    adapter(poster).move("acct", "@agent-a:test", "m1", hide_label="INBOX")
    assert poster.calls[0]["url"].endswith("/modify")
    assert "/move" not in poster.calls[0]["url"]
    assert poster.calls[0]["json"]["removeLabelIds"] == ["INBOX"]

    poster = RecordingPoster()
    adapter(poster).draft("acct", "@agent-a:test", subject="s", body="b", to=("c@example.com",))
    assert "/drafts" in poster.calls[0]["url"]
    assert _GMAIL_SEND_ENDPOINT not in poster.urls()

    poster = RecordingPoster()
    adapter(poster).draft(
        "acct", "@agent-a:test", item_id="d1", subject="s", body="b", to=("c@example.com",),
    )
    assert poster.calls[0]["url"].rstrip("/").endswith("/drafts/d1")
    assert _GMAIL_SEND_ENDPOINT not in poster.urls()

    poster = RecordingPoster(responses=[(200, {"id": "sent-1"})])
    adapter(poster).send(
        "acct", "@agent-a:test", subject="s", body="b", to=("c@example.com",),
    )
    assert poster.calls[0]["url"] == _GMAIL_SEND_ENDPOINT


def test_mc_09_graph_maps_folders_categories_and_does_not_construct_a_client():
    from axiom.extensions.builtins.connect.mail import GraphMailAdapter, MailAccount

    account = MailAccount.from_mapping({
        "account_id": "acct", "provider": "graph", "vault_ref": "vault://mail/acct",
    })
    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.list("acct", "@agent-a:test", query="from:alice")
    assert poster.calls[0]["method"] == "GET"
    assert poster.calls[0]["url"].split("?", 1)[0].endswith("/me/messages")
    assert poster.calls[0]["headers"]["Authorization"] == "Bearer graph-bearer"

    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.move("acct", "@agent-a:test", "m1", folder="archive-id")
    assert poster.calls[0]["url"].endswith("/me/messages/m1/move")
    assert poster.calls[0]["json"]["destinationId"] == "archive-id"

    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.label("acct", "@agent-a:test", "m1", add=("News",), remove=("Promos",))
    assert poster.calls[0]["method"] == "PATCH"
    assert "News" in poster.calls[0]["json"]["categories"]
    assert "Promos" not in poster.calls[0]["json"]["categories"]

    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.mark_read("acct", "@agent-a:test", "m1")
    assert poster.calls[0]["json"] == {"isRead": True}

    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.draft("acct", "@agent-a:test", subject="s", body="b", to=("c@example.com",))
    assert poster.calls[0]["method"] == "POST"
    assert poster.calls[0]["url"].endswith("/me/messages")
    assert not poster.calls[0]["url"].endswith("/send")

    poster = RecordingPoster()
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "graph-bearer")
    adapter.send("acct", "@agent-a:test", item_id="m1")
    assert poster.calls[0]["url"].endswith("/me/messages/m1/send")
    import axiom.extensions.builtins.connect.mail.graph as graph_mod
    source = inspect.getsource(graph_mod)
    assert "httpx" not in source
    assert "Client(" not in source


def test_mc_10_exchange_selects_ews_or_imap_from_the_account_not_a_product_name():
    from axiom.extensions.builtins.connect.mail import (
        ExchangeMailAdapter,
        MailAccount,
        MailItem,
    )

    class Ews:
        def __init__(self):
            self.moves = []
            self.reads = []

        def move_item(self, item_id, folder_id):
            self.moves.append((item_id, folder_id))
            return {"id": item_id, "folder": folder_id, "subject": "s", "unread": True,
                    "headers": {"From": "a@example.com"}}

        def set_read(self, item_id):
            self.reads.append(item_id)
            return {"id": item_id, "folder": "inbox", "subject": "s", "unread": False,
                    "headers": {"From": "a@example.com"}}

    class Imap:
        def __init__(self):
            self.stores = []
            self.copies = []

        def store(self, item_id, flags):
            self.stores.append((item_id, flags))
            return {"id": item_id, "folder": "INBOX", "subject": "s", "unread": False,
                    "headers": {"From": "a@example.com"}}

        def copy(self, item_id, mailbox):
            self.copies.append((item_id, mailbox))
            return {"id": item_id, "folder": mailbox, "subject": "s", "unread": True,
                    "headers": {"From": "a@example.com"}}

    ews, imap = Ews(), Imap()
    ews_account = MailAccount.from_mapping({
        "account_id": "ex", "provider": "exchange", "vault_ref": "vault://mail/ex",
        "transport": "ews", "product": "named-in-config",
    })
    adapter = ExchangeMailAdapter(ews_account, ews=ews, imap=imap)
    moved = adapter.move("ex", "@agent-a:test", "m1", folder="archive")
    read = adapter.mark_read("ex", "@agent-a:test", "m1")
    assert isinstance(moved, MailItem) and isinstance(read, MailItem)
    assert ews.moves == [("m1", "archive")]
    assert ews.reads == ["m1"]
    assert imap.copies == [] and imap.stores == []
    assert read.unread is False

    ews, imap = Ews(), Imap()
    imap_account = MailAccount.from_mapping({
        "account_id": "ex", "provider": "exchange", "vault_ref": "vault://mail/ex",
        "transport": "imap", "product": "named-in-config",
    })
    adapter = ExchangeMailAdapter(imap_account, ews=ews, imap=imap)
    moved = adapter.move("ex", "@agent-a:test", "m1", folder="Archive")
    read = adapter.mark_read("ex", "@agent-a:test", "m1")
    assert imap.copies == [("m1", "Archive")]
    assert imap.stores == [("m1", "\\Seen")]
    assert ews.moves == [] and ews.reads == []
    assert isinstance(moved, MailItem) and isinstance(read, MailItem)
    assert moved.folder == "Archive"


def test_mc_11_refused_and_allowed_calls_each_append_one_audit_record(tmp_path):
    from axiom.extensions.builtins.connect.mail import Grants
    from axiom.extensions.builtins.connect.mail.skills import bind

    grants = Grants()
    grants.allow("@agent-a:test", "acct", ("read",))
    reg = SkillRegistry()
    bind(reg)
    ctx = _ctx(reg, tmp_path, "@agent-a:test")
    common = {
        "account": "acct",
        "actor": "@agent-a:test",
        "connector": SpyConnector(),
        "grants": grants,
        "item_id": "m1",
        "body": "BODY-SENTINEL-9f3a",
        "headers": {"X-Test": "ya29.HEADERTOKEN"},
        "vault_value": "VAULT-VALUE-SENTINEL",
    }
    allowed = reg.invoke("mail.call", {**common, "operation": "list"}, ctx)
    refused = reg.invoke("mail.call", {**common, "operation": "send"}, ctx)
    assert allowed.ok is True
    assert refused.ok is False

    records = audit_trail.read_chain(tmp_path / "audit" / "actions.jsonl")
    assert len(records) == 2
    assert [rec["outcome"] for rec in records] == ["ok", "denied"]
    assert [rec["access"]["outcome"] for rec in records] == ["allowed", "refused"]
    for rec in records:
        assert rec["skill"] == "mail.call"
        assert rec["principal"] == "@agent-a:test"
        for key in ("seq", "ts", "params_digest", "outcome", "prev_hash", "hash"):
            assert key in rec
        access = rec["access"]
        assert access["actor"] == "@agent-a:test"
        assert access["account"] == "acct"
        assert access["scope"] in {"read", "send"}
        assert access["operation"] in {"list", "send"}
        assert "item_id" in access
    raw = (tmp_path / "audit" / "actions.jsonl").read_text(encoding="utf-8")
    assert "BODY-SENTINEL-9f3a" not in raw
    assert "ya29.HEADERTOKEN" not in raw
    assert "VAULT-VALUE-SENTINEL" not in raw
    assert records[1]["prev_hash"] == records[0]["hash"]


def test_mc_12_grants_are_per_agent_and_account():
    from axiom.extensions.builtins.connect.mail import Grants, MailService

    grants = Grants()
    grants.allow("@agent-a:test", "acct-1", ("read",))
    spy = SpyConnector()
    service = MailService(grants=grants, connector=spy)
    assert service.call("list", account="acct-1", actor="@agent-a:test").ok
    assert service.call("list", account="acct-2", actor="@agent-a:test").ok is False
    assert service.call("list", account="acct-1", actor="@agent-b:test").ok is False
    assert spy.calls == ["list"]


def test_mc_13_herald_gmail_send_stays_send_only_and_unregistered_as_mail():
    import axiom.extensions.builtins.connect.mail as mail
    from axiom.extensions.builtins.notifications.channels.email.factory import (
        email_provider_names,
    )
    from axiom.extensions.builtins.notifications.channels.email.gmail import GmailEmailProvider

    names = set(email_provider_names())
    assert "gmail" in names
    for extra in ("mail", "graph", "exchange", "mailbox"):
        assert extra not in names
    assert not hasattr(mail, "register_email_provider")

    poster = RecordingPoster(responses=[(200, {"id": "gmail-1"})])
    provider = GmailEmailProvider(access_token="ya29.test-token", poster=poster)
    result = provider.send(EmailMessage(
        to=("a@example.com",), subject="s", from_address="herald@example.com", body_text="b",
    ))
    assert result.ok is True
    assert poster.calls[0]["url"] == _GMAIL_SEND_ENDPOINT
    assert poster.calls[0]["url"].endswith("/users/me/messages/send")


def test_default_grant_table_names_no_shipped_agent():
    from axiom.extensions.builtins.connect.mail import Grants

    grants = Grants()
    for actor in ("@axi:local", "@desk:local", "@herald:local", "@clerk:local", "@ina:local"):
        assert grants.scopes_for(actor, "acct") == frozenset()


def test_mail_descriptor_carries_no_secret_value():
    from axiom.extensions.builtins.connect.connectors import mail_connector_descriptor

    descriptor = mail_connector_descriptor()
    assert descriptor.name == "ai.axiom.connector.mail"
    assert descriptor.setup is not None
    assert descriptor.setup.enabled_by_default is False
    assert any(var.name == "MAIL_VAULT_REF" and not var.is_secret for var in descriptor.env)
    for var in descriptor.env:
        if var.is_secret:
            assert var.default is None


def test_production_resolver_uses_the_outbound_credential_path(monkeypatch):
    pytest.importorskip("sqlalchemy")
    from axiom.extensions.builtins.connect.mail.credentials import resolve_vault_bearer
    from axiom.extensions.builtins.vault import outbound

    monkeypatch.setattr(outbound, "_default_credential_resolver", lambda ref: "resolved-" + ref)
    assert resolve_vault_bearer("vault://mail/acct") == "resolved-vault://mail/acct"


def test_thread_includes_sent_and_reports_an_existing_reply():
    from axiom.extensions.builtins.connect.mail import (
        Grants,
        MailItem,
        MailService,
        MemoryMailConnector,
    )

    box = MemoryMailConnector()
    box.add(MailItem(
        id="in1", account="acct", thread_id="t1", subject="Question", folder="Inbox",
    ))
    box.add(MailItem(
        id="out1", account="acct", thread_id="t1", subject="Re: Question", folder="Sent",
    ))
    box.add(MailItem(
        id="in2", account="acct", thread_id="t2", subject="Other", folder="Inbox",
    ))
    grants = Grants()
    grants.allow("@agent-a:test", "acct", ("read",))
    service = MailService(grants=grants, connector=box)
    thread = service.call("thread", account="acct", actor="@agent-a:test", thread_id="t1")
    assert thread.ok
    assert {item.id for item in thread.value} == {"in1", "out1"}
    replied = service.call("already_replied", account="acct", actor="@agent-a:test", thread_id="t1")
    quiet = service.call("already_replied", account="acct", actor="@agent-a:test", thread_id="t2")
    assert replied.ok and replied.value is True
    assert quiet.ok and quiet.value is False
    denied = Grants()
    refused = MailService(grants=denied, connector=box).call(
        "thread", account="acct", actor="@agent-a:test", thread_id="t1",
    )
    assert refused.ok is False


def test_gmail_thread_reads_the_thread_and_sent():
    from axiom.extensions.builtins.connect.mail import GmailMailAdapter, MailAccount

    account = MailAccount.from_mapping({
        "account_id": "acct", "provider": "gmail", "vault_ref": "vault://mail/acct",
    })
    poster = RecordingPoster(responses=[
        (200, {"messages": [{"id": "m1", "labelIds": ["INBOX"]}]}),
        (200, {"messages": [{"id": "m2", "threadId": "t1"}]}),
    ])
    seen = []
    adapter = GmailMailAdapter(account, poster=poster, resolver=lambda ref: seen.append(ref) or "bearer-1")
    assert adapter.already_replied("acct", "@agent-a:test", "t1") is True
    assert seen == ["vault://mail/acct"]
    assert "/threads/t1" in poster.calls[0]["url"]
    assert "q=in" in poster.calls[1]["url"] and "sent" in poster.calls[1]["url"]


def test_graph_thread_reads_the_conversation_and_sent_items():
    from axiom.extensions.builtins.connect.mail import GraphMailAdapter, MailAccount

    account = MailAccount.from_mapping({
        "account_id": "acct", "provider": "graph", "vault_ref": "vault://mail/acct",
    })
    poster = RecordingPoster(responses=[
        (200, {"value": [{"id": "m1"}]}),
        (200, {"value": [{"id": "m2"}]}),
    ])
    adapter = GraphMailAdapter(account, poster=poster, resolver=lambda ref: "bearer-1")
    assert adapter.already_replied("acct", "@agent-a:test", "t1") is True
    assert "sentitems" in poster.calls[1]["url"]
    assert "conversationId" in poster.calls[0]["url"]
    assert "conversationId" in poster.calls[1]["url"]


def test_exchange_thread_fails_closed_without_sent():
    from axiom.extensions.builtins.connect.mail import ExchangeMailAdapter, MailAccount

    account = MailAccount.from_mapping({
        "account_id": "ex", "provider": "exchange", "vault_ref": "vault://mail/ex",
        "transport": "imap",
    })

    class Partial:
        def thread_items(self, thread_id):
            return [{"id": "m1", "folder": "INBOX"}]

    adapter = ExchangeMailAdapter(account, imap=Partial())
    with pytest.raises(RuntimeError, match="Sent"):
        adapter.thread("ex", "@agent-a:test", "t1")

    class Full:
        def thread_items(self, thread_id):
            return [{"id": "m1", "folder": "INBOX"}]

        def sent_items(self, thread_id):
            return [{"id": "m2", "folder": "Sent"}]

    adapter = ExchangeMailAdapter(account, imap=Full())
    assert adapter.already_replied("ex", "@agent-a:test", "t1") is True


def test_context_provider_runs_before_draft_and_fails_closed():
    from axiom.extensions.builtins.connect.mail import (
        ContextAssembler,
        ContextFragment,
        ContextProvenance,
        Grants,
        MailService,
        MemoryMailConnector,
    )

    class Broken:
        name = "tickets"

        def scopes(self):
            return frozenset({"read"})

        def provide(self, request):
            raise RuntimeError("source down")

    class NeedsRead:
        name = "docs"

        def scopes(self):
            return frozenset({"read"})

        def provide(self, request):
            return ContextFragment(
                ok=True,
                provider=self.name,
                provenance=ContextProvenance(self.name, frozenset({"read"}), "doc:1"),
            )

    class Docs:
        name = "docs"

        def scopes(self):
            return frozenset()

        def provide(self, request):
            return ContextFragment(
                ok=True,
                provider=self.name,
                provenance=ContextProvenance(self.name, frozenset(), "doc:1"),
                text="should not be audited",
            )

    box = MemoryMailConnector()
    draft_only = Grants()
    draft_only.allow("@agent-a:test", "acct", ("draft",))
    blocked = MailService(
        grants=draft_only, connector=box, assembler=ContextAssembler((NeedsRead(),)),
    ).call("draft", account="acct", actor="@agent-a:test", subject="s", body="b")
    assert blocked.ok is False
    assert "failed closed" in blocked.errors[0]
    assert box.draft_items("acct") == ()

    both = Grants()
    both.allow("@agent-a:test", "acct", ("draft", "read"))
    crashed = MailService(
        grants=both, connector=box, assembler=ContextAssembler((Broken(),)),
    ).call("draft", account="acct", actor="@agent-a:test", subject="s", body="b")
    assert crashed.ok is False
    assert box.draft_items("acct") == ()

    built = MailService(
        grants=draft_only, connector=box, assembler=ContextAssembler((Docs(),)),
    ).call("draft", account="acct", actor="@agent-a:test", subject="s", body="hello")
    assert built.ok is True
    assert built.provenance[0].source == "doc:1"
    assert len(box.draft_items("acct")) == 1


def test_send_is_an_approved_draft_verbatim_and_the_split_is_not_granted():
    from axiom.extensions.builtins.connect.mail import (
        RECOMMENDED_SPLIT,
        Grants,
        MailService,
        MemoryMailConnector,
    )

    assert RECOMMENDED_SPLIT["clerk"] == frozenset({"read", "label", "move", "draft"})
    assert RECOMMENDED_SPLIT["herald"] == frozenset({"send"})
    assert "desk" not in RECOMMENDED_SPLIT
    grants = Grants()
    for actor in ("@clerk:local", "@herald:local", "@desk:local"):
        assert grants.scopes_for(actor, "acct") == frozenset()

    box = MemoryMailConnector()
    draft = box.draft("acct", "@agent-a:test", subject="s", body="hello", to=("a@example.com",))
    send = Grants()
    send.allow("@agent-a:test", "acct", ("send",))
    service = MailService(grants=send, connector=box)
    refused = service.call("send", account="acct", actor="@agent-a:test", item_id=draft.id)
    assert refused.ok is False
    assert refused.errors == ("send requires an approved draft",)
    assert box.sent_items("acct") == ()

    box.note_approval("acct", draft.id)
    rewritten = service.call(
        "send", account="acct", actor="@agent-a:test", item_id=draft.id, body="rewritten",
    )
    assert rewritten.ok is False
    assert rewritten.errors == ("send is verbatim",)
    assert box.pending_draft("acct", draft.id) is not None

    sent = service.call("send", account="acct", actor="@agent-a:test", item_id=draft.id)
    assert sent.ok is True
    assert sent.value.body == "hello"
    assert sent.value.to == ("a@example.com",)
    assert sent.value.folder == "Sent"
    assert box.draft_items("acct") == ()
