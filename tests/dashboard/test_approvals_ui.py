"""Dashboard: the /v3/approvals inbox and the decide endpoint.

Pinned: anyone can look; deciding needs the ``approve`` right; the decider
is the acting user, never a form value; a second decision is refused and
says who won.
"""

import pytest

try:
    from fastapi.testclient import TestClient

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False

try:
    import mongomock

    MONGOMOCK_AVAILABLE = True
except ImportError:
    MONGOMOCK_AVAILABLE = False

pytestmark = pytest.mark.skipif(
    not FASTAPI_AVAILABLE or not MONGOMOCK_AVAILABLE, reason="fastapi or mongomock not installed"
)

SOURCE = """
namespace demo.ui {
    use fw.human
    workflow Gate() => (ok: Boolean) andThen {
        gate = fw.human.Approve(subject = "Publish the <b>site</b>", payload = "<script>x</script>")
        yield Gate(ok = gate.approved)
    }
}
"""


@pytest.fixture
def client():
    from facetwork.dashboard import dependencies as deps
    from facetwork.dashboard.app import create_app
    from facetwork.runtime.mongo_store import MongoStore

    store = MongoStore(database_name="fw_test_approvals_ui", client=mongomock.MongoClient())
    app = create_app()
    app.dependency_overrides[deps.get_store] = lambda: store
    with TestClient(app) as tc:
        yield tc, store
    store.drop_database()
    store.close()


def _pending(store):
    from facetwork import emit_dict, parse
    from facetwork.ast_utils import find_workflow
    from facetwork.runtime import Evaluator, Telemetry, approvals

    program = emit_dict(parse(SOURCE))
    wf = find_workflow(program, "demo.ui.Gate") or find_workflow(program, "Gate")
    Evaluator(persistence=store, telemetry=Telemetry(enabled=False)).execute(
        wf, inputs={}, program_ast=program
    )
    [a] = approvals.list_pending(store)
    return a


def _act_as(tc, store, email, rights=()):
    from facetwork.runtime.entities import User

    store.save_user(User(email=email, first_name="T", rights=list(rights)))
    tc.post("/v3/users/act-as", data={"email": email, "next": "/"}, follow_redirects=False)


def test_inbox_lists_it_and_escapes_subject_and_payload(client):
    tc, store = client
    a = _pending(store)
    r = tc.get("/v3/approvals")
    assert r.status_code == 200
    assert "Publish the &lt;b&gt;site&lt;/b&gt;" in r.text
    d = tc.get(f"/v3/approvals/{a.task_id}")
    assert d.status_code == 200
    assert "<script>x</script>" not in d.text  # shown as data, never markup
    assert "approve</b> right" in d.text  # no right: no buttons


def test_deciding_needs_the_right(client):
    from facetwork.runtime import approvals

    tc, store = client
    a = _pending(store)
    _act_as(tc, store, "nobody@example.org")
    r = tc.post(
        f"/v3/approvals/{a.task_id}/decide", data={"decision": "approve"}, follow_redirects=False
    )
    assert r.status_code == 303 and "approve%20right" in r.headers["location"]
    assert approvals.get(store, a.task_id).pending


def test_decider_is_the_acting_user_and_a_second_decision_is_refused(client):
    from facetwork.runtime import approvals

    tc, store = client
    a = _pending(store)
    _act_as(tc, store, "boss@example.org", rights=["approve"])
    page = tc.get(f"/v3/approvals/{a.task_id}")
    assert 'value="approve"' in page.text
    r = tc.post(
        f"/v3/approvals/{a.task_id}/decide",
        # A forged decided_by in the form must be ignored.
        data={"decision": "reject", "comment": "not yet", "decided_by": "ceo@example.org"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    got = approvals.get(store, a.task_id)
    assert got.decision["decided_by"] == "boss@example.org"
    assert got.decision["approved"] is False and got.decision["comment"] == "not yet"

    again = tc.post(
        f"/v3/approvals/{a.task_id}/decide", data={"decision": "approve"}, follow_redirects=True
    )
    assert "already rejected by boss@example.org" in again.text
    decided = tc.get("/v3/approvals?tab=decided")
    assert "rejected" in decided.text and "boss@example.org" in decided.text


def test_tasks_page_does_not_flag_an_approval_as_handlerless(client):
    tc, store = client
    _pending(store)
    r = tc.get("/v3/tasks?state=pending")
    assert r.status_code == 200
    assert "no matching live handler" not in r.text
