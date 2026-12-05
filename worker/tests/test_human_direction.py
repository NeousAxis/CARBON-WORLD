"""
test_human_direction.py: BURN and MINT chosen by the reviewer on an Analyst
rejection card (2026-12-05).

Cyril: "A LA BASE C'ETAIT MOI QUI DEVAIT CONFIRMER LE BURN OU LE MINT DANS LE
REVIEW". A rejection card now offers BURN, MINT and REJECT. BURN or MINT sends
the article to the next pipeline run with that direction imposed: the
analysts' reading only prices it (magnitude-driven amount), and the reconciler,
Sentinel and learned resolver never get a say.

Run with:
    cd /Users/cyrilleger/CARBON-WORLD
    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 venv/bin/python -m pytest worker/tests/test_human_direction.py -v
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config  # noqa: E402
import db  # noqa: E402
import resolve_review as resolve_cli  # noqa: E402
from agents import analyst as analyst_a  # noqa: E402
from agents import scorer  # noqa: E402
from agents import writer  # noqa: E402

URL = "https://example.org/data-center-tax-break"
REJECTION = {"validation": False, "reason": "No concrete action by an identifiable actor."}
B_DISAGREES = {"validation": True, "decision": "BURN", "final_score": 7.2}

READING = {
    "validation": True,
    "decision": "BURN",
    "final_score": 6.4,
    "confidence": 7,
    "event_scope": "regional",
    "positive_aspects": [{"description": "Local jobs", "magnitude": 4}],
    "negative_aspects": [{"description": "Water and power draw", "magnitude": 7}],
    "justification": "County grants a tax break to a data center.",
    "event_country": "US",
}


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    db.close_connection()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "carbon.db"))
    db._get_conn()
    yield
    db.close_connection()


@pytest.fixture
def offline(monkeypatch):
    """No LLM, no training log, no export files. The chain is stubbed per test."""
    monkeypatch.setattr(analyst_a, "_build_human_review_hint", lambda article: "")
    monkeypatch.setattr(writer, "log_training_data", lambda record: True)

    def _no_resolver(event):
        raise AssertionError("the learned resolver must not see a human decision")

    monkeypatch.setattr(writer, "try_auto_resolve", _no_resolver)

    def _no_chain(*args, **kwargs):
        raise AssertionError("no Solana transaction expected")

    monkeypatch.setattr(writer, "execute_decision", _no_chain)
    monkeypatch.setattr(resolve_cli, "export_events", lambda: None)


def _row(review_id: int) -> dict:
    return dict(db._get_conn().execute(
        "SELECT * FROM review_queue WHERE id = ?", (review_id,)
    ).fetchone())


def _count(table: str) -> int:
    return db._get_conn().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _rejection_card(monkeypatch) -> int:
    monkeypatch.setattr(analyst_a, "call_deep", lambda **kwargs: dict(REJECTION))
    article = {"title": "Data Center Gets Massive Tax Break", "link": URL,
               "source": "NRDC News", "description": ""}
    assert analyst_a.analyze(article) is None
    db.mark_rejection_disagreement(article["_rejection_review_id"],
                                   article["_analyst_a_rejection"], dict(B_DISAGREES))
    return db._get_conn().execute(
        "SELECT id FROM review_queue WHERE event_url = ?", (URL,)).fetchone()["id"]


def _click(monkeypatch, review_id: int, verdict: str) -> int:
    monkeypatch.setattr(sys, "argv", ["resolve_review.py", str(review_id), verdict])
    return resolve_cli.main()


def _pinned_article(monkeypatch, verdict: str) -> dict:
    review_id = _rejection_card(monkeypatch)
    assert _click(monkeypatch, review_id, verdict) == 0
    [article] = db.get_reanalysis_articles()
    return article


@pytest.mark.parametrize("verdict, direction", [("burn", "BURN"), ("mint", "MINT")])
def test_click_queues_the_article_with_the_direction(fresh_db, offline, monkeypatch,
                                                     verdict, direction):
    review_id = _rejection_card(monkeypatch)
    assert _click(monkeypatch, review_id, verdict) == 0
    row = _row(review_id)
    assert row["status"] == "reanalyze"
    assert row["human_direction"] == direction
    assert row["rejection_verdict"] == "reversed"
    assert _count("carbon_events") == 0

    [article] = db.get_reanalysis_articles()
    assert article["_human_direction"] == direction
    assert article["_human_validated"] is True


def test_analyze_anyway_leaves_the_direction_to_the_analysts(fresh_db, offline, monkeypatch):
    review_id = _rejection_card(monkeypatch)
    assert _click(monkeypatch, review_id, "reverse") == 0
    assert _row(review_id)["human_direction"] is None
    [article] = db.get_reanalysis_articles()
    assert article["_human_direction"] is None


def test_event_is_written_in_the_human_direction(fresh_db, offline, monkeypatch):
    import main
    monkeypatch.setattr(writer, "execute_decision", lambda *args, **kwargs: None)
    article = _pinned_article(monkeypatch, "mint")

    # Analyst A read it as a BURN: the human's MINT still wins
    results_a = [{"article": article, "analysis": dict(READING)}]
    [event] = main._pinned_events([article], results_a, [])
    expected = scorer._compute_magnitude_amount(dict(READING, decision="MINT"))
    assert expected > 0
    assert event["analysis"]["decision"] == "MINT"
    assert event["analysis"]["amount_cbwd"] == expected
    assert event["_needs_review"] is False

    assert main.write_batch([event]) == 1
    written = dict(db._get_conn().execute(
        "SELECT decision, amount_crbn, final_score, confidence, justification "
        "FROM carbon_events WHERE event_url = ?", (URL,)).fetchone())
    assert written["decision"] == "MINT"
    assert written["amount_crbn"] == expected
    assert (written["final_score"], written["confidence"]) == (0.0, 10)
    assert written["justification"].startswith("[MINT chosen by the human reviewer")

    db.settle_reanalysis([article])
    row = _row(article["_review_id"])
    assert row["status"] == "reanalyzed"
    assert row["final_decision"] == "MINT"


def test_second_rejection_is_priced_by_analyst_b(fresh_db, offline, monkeypatch):
    import main
    article = _pinned_article(monkeypatch, "burn")
    monkeypatch.setattr(analyst_a, "call_deep", lambda **kwargs: dict(REJECTION))
    assert analyst_a.analyze(article) is None
    # No hand-back to the human: the row waits for this run's outcome
    assert _row(article["_review_id"])["status"] == "reanalyze"
    assert article["_pinned_a_rejection"]["validation"] is False

    reading_b = dict(READING, decision="MINT")
    [event] = main._pinned_events([article], [], [{"article": article, "analysis": reading_b}])
    assert event["analysis"]["decision"] == "BURN"
    assert event["analysis"]["amount_cbwd"] == scorer._compute_magnitude_amount(
        dict(reading_b, decision="BURN"))
    assert event["_analyst_a"]["validation"] is False


def test_no_reading_hands_the_card_back(fresh_db, offline, monkeypatch):
    import main
    article = _pinned_article(monkeypatch, "burn")
    assert main._pinned_events([article], [], []) == []

    db.settle_reanalysis([article])
    row = _row(article["_review_id"])
    assert row["status"] == "pending"
    assert row["human_direction"] is None
    assert row["sentinel_concern"].startswith("Your BURN could not be applied")
    assert _count("carbon_events") == 0


def test_direction_only_with_reverse(fresh_db, offline, monkeypatch):
    review_id = _rejection_card(monkeypatch)
    assert db.resolve_review(review_id, "approve", human_direction="BURN") is False
    assert db.resolve_review(review_id, "reverse", human_direction="NEUTRAL") is False
    assert _row(review_id)["status"] == "pending"


@pytest.mark.parametrize("verdict, decision", [("burn", "BURN"), ("mint", "MINT")])
def test_burn_mint_on_a_scored_card(fresh_db, offline, monkeypatch, verdict, decision):
    review_id = db.add_to_review_queue({
        "event_title": "Scored event", "event_url": URL, "event_source": "Test Wire",
        "suggested_decision": "MINT", "suggested_amount_crbn": 50000,
        "analyst_a_verdict": dict(READING), "analyst_b_verdict": dict(READING, decision="MINT"),
        "reconciler_verdict": {"decision": "MINT", "final_score": 3.0, "confidence": 6},
    })
    assert _click(monkeypatch, review_id, verdict) == 0
    written = db._get_conn().execute(
        "SELECT decision, amount_crbn FROM carbon_events WHERE event_url = ?", (URL,)).fetchone()
    assert tuple(written) == (decision, 50000)
    assert _row(review_id)["human_verdict"] == ("reverse" if decision == "BURN" else "approve")


def test_full_run_writes_the_pinned_event_and_keeps_the_rest(fresh_db, offline, monkeypatch):
    """The real main.main() on one pinned row and one ordinary article: the
    pinned one is written in the human direction and closed, the ordinary one
    still goes through the reconciler, Sentinel and scorer."""
    import main
    article = _pinned_article(monkeypatch, "mint")
    ordinary = {"title": "City opens a protected wetland", "link": "https://example.org/wetland",
                "source": "Test Wire", "description": "A 40 ha wetland is now protected."}
    burn_reading = dict(READING, decision="BURN", final_score=7.0,
                        snapshot_score=7.0, trajectory_score=7.0, revaluation_score=7.0,
                        prospective_score=7.0,
                        prospective_scenarios=[{"score": 7.0, "probability": 1.0}],
                        positive_aspects=[{"description": "Habitat", "magnitude": 6}])

    def analysts(articles):
        return [{"article": a, "analysis": dict(READING if a["link"] == URL else burn_reading)}
                for a in articles]

    reconciled, sentinel_seen = [], []
    real_reconcile = main.reconcile_batch

    def spy_reconcile(pairs):
        reconciled.extend(p["article"]["link"] for p in pairs)
        return real_reconcile(pairs)

    def sentinel(events):
        sentinel_seen.extend(e["article"]["link"] for e in events)
        return [dict(e, _needs_review=False, _sentinel={"coherent": True}) for e in events]

    chain = []
    monkeypatch.setattr(writer, "execute_decision",
                        lambda decision, amount, event_id=None: chain.append((decision, amount)))
    monkeypatch.setattr(sys, "argv", ["main.py", "--force"])
    monkeypatch.setattr(main, "collect", lambda conn=None: [dict(ordinary)])
    monkeypatch.setattr(main, "classify_batch", lambda arts, conn=None: (arts, []))
    monkeypatch.setattr(main, "analyze_batch_a", analysts)
    monkeypatch.setattr(main, "analyze_batch_b", analysts)
    monkeypatch.setattr(main, "reconcile_batch", spy_reconcile)
    monkeypatch.setattr(main, "sentinel_check", sentinel)
    monkeypatch.setattr(main, "export_events", lambda: None)
    monkeypatch.setattr(main, "set_last_run", lambda when: None)
    monkeypatch.setattr(main, "report", lambda **kwargs: None)

    assert main.main() == 0

    assert reconciled == [ordinary["link"]] and sentinel_seen == [ordinary["link"]]
    events = {r["event_url"]: (r["decision"], r["amount_crbn"]) for r in db._get_conn().execute(
        "SELECT event_url, decision, amount_crbn FROM carbon_events")}
    pinned_amount = scorer._compute_magnitude_amount(dict(READING, decision="MINT"))
    assert events[URL] == ("MINT", pinned_amount)
    assert events[ordinary["link"]][0] == "BURN"
    assert ("MINT", pinned_amount) in chain
    row = _row(article["_review_id"])
    assert (row["status"], row["final_decision"]) == ("reanalyzed", "MINT")
