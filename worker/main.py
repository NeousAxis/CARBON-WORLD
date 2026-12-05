"""
main.py — CARBON WORLD Pipeline Orchestrator (8-agent verification edition).

Pipeline:
  Collector -> Classifier -> Analyst A (Qwen3) ┐
                             Analyst B (Llama) ┘ (parallel)
             -> Reconciler (Qwen3) -> Sentinel (GPT-OSS-120B)
             -> Scorer -> Writer (Solana or review_queue) -> Reporter

Usage:
  python main.py            # normal run (respects MIN_HOURS_BETWEEN_RUNS)
  python main.py --force    # ignore minimum delay
  python main.py --dry-run  # analysis without DB writes / Solana tx
"""

import argparse
import logging
import logging.handlers
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

# --- Logging setup (before any internal imports) ---
_LOG_DIR = Path(__file__).parent.parent / "logs"
_LOG_DIR.mkdir(exist_ok=True)
_LOG_FILE = _LOG_DIR / "worker.log"

_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

_file_handler = logging.handlers.RotatingFileHandler(
    _LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8",
)
_file_handler.setFormatter(_formatter)

_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setFormatter(_formatter)

logging.basicConfig(level=logging.INFO, handlers=[_file_handler, _stdout_handler])

logger = logging.getLogger("carbon.pipeline")

# --- Internal imports (after logging) ---
try:
    import config  # noqa: F401 — triggers env var validation on import
    from config import MAX_ARTICLES_PER_RUN, MIN_HOURS_BETWEEN_RUNS
    from db import (event_exists, save_event, update_tx_hash, update_embedding,
                    mark_submission_scored, mark_submission_rejected)
    import db as _db_module
    from state import should_run_now, set_last_run
    from agents.collector import collect
    from agents.classifier import classify_batch
    from agents.analyst import analyze_batch as analyze_batch_a
    from agents.analyst_b import analyze_batch as analyze_batch_b
    from agents.reconciler import reconcile_batch
    from agents.sentinel import sentinel_check
    from agents.scorer import score_batch
    from agents.writer import write_batch
    from agents.reporter import report
    from exporter import export_events
except EnvironmentError as exc:
    logger.critical("Invalid configuration: %s", exc)
    sys.exit(1)


def _write_cache_hits(articles: list[dict]) -> int:
    """
    Persist articles that were resolved by the semantic cache without LLM analysis.

    Each article already carries the verdict fields copied from the source event:
      decision, amount_crbn, final_score, confidence, embedding, _cache_source_id

    The Solana tx is intentionally skipped for cache hits — only genuinely new
    analyses should trigger on-chain transactions.  The row is saved to carbon_events
    with reused_from_event_id pointing to the source event for full traceability.

    Returns the number of events successfully written.
    """
    count = 0
    for article in articles:
        title = article.get("title", "")
        link = article.get("link", "")

        if event_exists(link):
            logger.info("Cache hit already in DB, skipping: '%s'", title[:60])
            continue

        event_data = {
            "event_title": title[:500],
            "event_url": link,
            "event_source": article.get("source", ""),
            "decision": article.get("decision", "NEUTRAL"),
            "amount_crbn": article.get("amount_crbn", 0),
            "final_score": article.get("final_score", 0.0),
            "confidence": article.get("confidence", 0),
            "justification": f"Semantic cache reuse (cosine={article.get('_cache_cosine', 0):.3f}) from event #{article.get('_cache_source_id', '?')}",
            "tx_hash": None,
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "embedding": article.get("embedding"),
            "reused_from_event_id": article.get("_cache_source_id"),
        }

        saved = save_event(event_data)
        if saved:
            count += 1
            logger.info(
                "Cache-hit saved: [%s] %d CBWD | '%s' (source_event=#%s, cosine=%.3f)",
                event_data["decision"],
                event_data["amount_crbn"],
                title[:50],
                article.get("_cache_source_id", "?"),
                article.get("_cache_cosine", 0.0),
            )
        else:
            logger.warning("Cache-hit save failed for '%s'", title[:60])

    logger.info("Cache-hit writer: %d/%d events saved.", count, len(articles))
    return count


def _update_submission_lifecycle(scored_events: list[dict]) -> None:
    """
    After writer phase: mark partner submissions as scored (if event saved to DB)
    or rejected_invalid (if classifier/analyst rejected them).

    scored_events is a list of {article, analysis, ...} dicts where article may
    carry _from_submission=True and _submission_id.
    """
    for event in scored_events:
        article = event.get("article", {})
        if not article.get("_from_submission"):
            continue
        sub_id = article.get("_submission_id")
        if not sub_id:
            continue

        # Look up the resulting carbon_events id by URL
        link = article.get("link", "")
        try:
            conn = _db_module._get_conn()
            row = conn.execute(
                "SELECT id FROM carbon_events WHERE event_url = ? LIMIT 1",
                (link,),
            ).fetchone()
            if row:
                event_id = row["id"]
                mark_submission_scored(sub_id, event_id)
                logger.info("Submission %s scored -> event_id=%d", sub_id, event_id)
            else:
                # Writer put it in review_queue (Sentinel-flagged) — leave as classifying
                logger.info(
                    "Submission %s not in carbon_events yet (possibly review_queue).", sub_id
                )
        except Exception as exc:
            logger.warning("Could not update submission lifecycle for %s: %s", sub_id, exc)

    # Mark any submissions that went through classifier but were rejected INVALID
    # We check: any article with _from_submission in invalid_articles can't be retrieved
    # here since they don't reach scored_events — those are handled during classify_batch
    # by the classifier itself. This is handled in the post-classifier block below in main().


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CARBON WORLD Multi-Agent Pipeline")
    parser.add_argument("--force", action="store_true", help="Ignore minimum delay.")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without saving.")
    return parser.parse_args()


def _run_analysts_parallel(valid_articles: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Run Analyst A and Analyst B concurrently on the same input.
    Returns (analyst_a_results, analyst_b_results).
    Each result is a list of {'article', 'analysis'} dicts.
    """
    logger.info("Launching Analyst A and Analyst B in parallel (ThreadPoolExecutor)")
    with ThreadPoolExecutor(max_workers=2) as pool:
        future_a = pool.submit(analyze_batch_a, valid_articles)
        future_b = pool.submit(analyze_batch_b, valid_articles)
        results_a = future_a.result()
        results_b = future_b.result()
    logger.info("Analyst A returned %d events, Analyst B returned %d events.", len(results_a), len(results_b))
    return results_a, results_b


def _route_analyst_rejections(articles: list[dict], results_b: list[dict]) -> list[dict]:
    """Analyst A judged these articles not actionable; Analyst B has read them
    too. B scoring BURN or MINT -> the article follows B's verdict through the
    normal path (Cyril's rule of 2026-10-19, see db.B_APPLIED_REASON): it is
    returned for the B-only pairs. B agreeing or silent -> settled or parked
    by db.route_analyst_rejection."""
    b_by_link = {r["article"].get("link", ""): r["analysis"] for r in results_b}
    b_only: list[dict] = []
    counts: dict[str, int] = {}
    for article in articles:
        rejection = article.get("_analyst_a_rejection")
        if rejection is None:
            continue
        outcome = article.get("_analyst_b_outcome")
        # B's own rejection is kept as its verdict for the audit trail
        b_verdict = (b_by_link.get(article.get("link", ""))
                     or (article.get("_analyst_b_rejection") if outcome == "rejected" else None))
        try:
            review_id = article.get("_rejection_review_id")
            if review_id is None:
                review_id = _db_module.park_analyst_rejection(article, rejection)
            if review_id is None:
                continue
            if _db_module.b_decision(b_verdict) in ("BURN", "MINT"):
                # Kept hidden with B's verdict: a run cut short leaves it for
                # the next run's B-only backlog
                _db_module.attach_b_verdict(review_id, b_verdict)
                article["_rejection_review_id"] = review_id
                article["_b_verdict"] = dict(b_verdict, decision=_db_module.b_decision(b_verdict))
                article["_b_only"] = True
                b_only.append(article)
                routed = "b_only"
            else:
                routed = _db_module.route_analyst_rejection(
                    review_id, rejection, b_verdict, outcome, article.get("link", ""))
        except Exception as exc:
            logger.warning("Could not route Analyst rejection '%s': %s",
                           article.get("title", "")[:60], exc)
            continue
        counts[routed] = counts.get(routed, 0) + 1
    if counts:
        logger.info("Analyst rejections routed: %s", counts)
    return b_only


def _b_only_pairs(articles: list[dict]) -> list[dict]:
    """Pairs for articles that follow Analyst B's verdict alone: B's analysis
    on both sides, like the A-only fallback when B fails, so the reconciler
    keeps it and the learned resolver sees a consensus."""
    return [{"article": a, "_analyst_a": a["_b_verdict"], "_analyst_b": a["_b_verdict"]}
            for a in articles if a.get("_b_verdict")]


def _pinned_events(articles: list[dict], results_a: list[dict],
                   results_b: list[dict]) -> list[dict]:
    """Events for the articles on which Cyril chose BURN or MINT in /review
    (Analyst rejection cards, 2026-12-05). His direction is the decision; the
    analysts' reading only prices it, with the magnitude-driven amount every
    event gets (scorer._compute_magnitude_amount). A's reading first, B's when
    A rejected the article again or failed. Neither: no event, and
    db.settle_reanalysis hands the card back to him. Reconciler, Sentinel and
    the learned resolver are skipped: a human decided."""
    from agents.scorer import _compute_magnitude_amount
    by_a = {r["article"].get("link", ""): r["analysis"] for r in results_a}
    by_b = {r["article"].get("link", ""): r["analysis"] for r in results_b}
    events: list[dict] = []
    for article in articles:
        direction = article.get("_human_direction")
        if direction not in ("BURN", "MINT"):
            continue
        link = article.get("link", "")
        base = by_a.get(link) or by_b.get(link)
        if not base:
            logger.warning("No analysis to price the human %s on '%s': card handed back.",
                           direction, article.get("title", "")[:60])
            continue
        analysis = dict(base)
        analysis["decision"] = direction
        analysis["amount_cbwd"] = _compute_magnitude_amount(analysis)
        # Human override marker, the same as a REVERSE click (resolve_review.py)
        analysis["final_score"] = 0.0
        analysis["confidence"] = 10
        events.append({
            "article": article,
            "analysis": analysis,
            "_analyst_a": by_a.get(link) or article.get("_pinned_a_rejection"),
            "_analyst_b": by_b.get(link),
            "_disagreement": False,
            "_reconciler_reason": f"human_direction_{direction}",
            "_needs_review": False,
        })
        logger.info("Human %s on '%s': %d CBWD (priced by Analyst %s).",
                    direction, article.get("title", "")[:60], analysis["amount_cbwd"],
                    "A" if link in by_a else "B")
    return events


def _merge_ab_by_url(results_a: list[dict], results_b: list[dict]) -> list[dict]:
    """
    Match Analyst A and Analyst B outputs by article URL.
    Returns a list of {article, _analyst_a, _analyst_b} dicts, only for articles
    that BOTH analysts produced a verdict on. Articles analyzed by only one side
    are logged and skipped (reconciler needs two verdicts).
    """
    by_url_b = {r["article"].get("link", ""): r["analysis"] for r in results_b}
    merged: list[dict] = []
    for ra in results_a:
        link = ra["article"].get("link", "")
        analysis_b = by_url_b.get(link)
        if analysis_b is None:
            # B failed (usually Groq 429 on free tier). Fall back to A-only — sentinel
            # still catches bad outputs downstream. Better to have A's verdict than nothing.
            logger.warning(
                "Analyst B failed for '%s' — proceeding with A-only (sentinel still runs).",
                ra["article"].get("title", "")[:60],
            )
            merged.append({
                "article": ra["article"],
                "_analyst_a": ra["analysis"],
                "_analyst_b": ra["analysis"],  # duplicate A as B fallback — reconciler returns A
            })
            continue
        merged.append({
            "article": ra["article"],
            "_analyst_a": ra["analysis"],
            "_analyst_b": analysis_b,
        })
    logger.info("Merged A/B verdicts: %d events (A+B or A-only fallback).", len(merged))
    return merged


def main() -> int:
    args = _parse_args()

    logger.info("=" * 60)
    logger.info("  CARBON WORLD Pipeline started (8-agent verification)")
    logger.info("  Mode: %s", "DRY-RUN" if args.dry_run else "PRODUCTION")
    logger.info("=" * 60)

    # --- Pre-check ---
    if not args.force and not should_run_now(MIN_HOURS_BETWEEN_RUNS):
        return 0

    # === Phase 1/8: COLLECTOR ===
    logger.info("=== Phase 1/8: COLLECTOR ===")
    try:
        _db_conn = _db_module._get_conn()
        articles = collect(conn=_db_conn)
    except Exception as exc:
        logger.critical("Collector failed: %s", exc)
        return 1
    total_collected = len(articles)

    # Persist the full firehose (every collected article) for GET /api/v1/firehose,
    # independently of whether it survives classification. Non-fatal.
    try:
        inserted = _db_module.save_raw_articles(articles, conn=_db_conn)
        pruned = _db_module.prune_raw_articles(conn=_db_conn)
        logger.info("Firehose: %d new raw articles persisted (%d pruned).", inserted, pruned)
    except Exception as exc:
        logger.warning("Could not persist raw articles (non-fatal): %s", exc)

    # Filter already-seen articles (carbon_events OR review_queue)
    new_articles = []
    for article in articles:
        try:
            if event_exists(article["link"]):
                continue
            new_articles.append(article)
        except Exception:
            new_articles.append(article)
    total_new = len(new_articles)
    logger.info(
        "New articles after DB filter: %d (already seen: %d)",
        total_new,
        total_collected - total_new,
    )

    if total_new > MAX_ARTICLES_PER_RUN:
        logger.info("Capping at %d articles.", MAX_ARTICLES_PER_RUN)
        new_articles = new_articles[:MAX_ARTICLES_PER_RUN]
    total_classified = len(new_articles)

    # Analyst rejections a human overruled in /review ("actionable after all").
    # Their URL already owns a review_queue row, so they skip the seen filter
    # and the classifier and go straight to the analysts.
    reanalysis_articles = _db_module.get_reanalysis_articles()
    if reanalysis_articles:
        logger.info("Human-validated articles to re-analyse: %d", len(reanalysis_articles))

    # A rejections Analyst B scored, still waiting for the B-only path (the
    # /review backlog of 2026-10-16/19, or a run cut short)
    b_only_backlog = [] if args.dry_run else _db_module.get_b_only_backlog(limit=20)
    if b_only_backlog:
        logger.info("A rejections to settle on Analyst B's verdict: %d", len(b_only_backlog))

    if not new_articles and not reanalysis_articles and not b_only_backlog:
        logger.info("No new articles to process.")
        export_events()
        set_last_run(datetime.now(tz=timezone.utc))
        return 0

    # === Phase 2/8: CLASSIFIER ===
    logger.info("=== Phase 2/8: CLASSIFIER (%d articles) ===", total_classified)
    # Pass the DB connection so the semantic cache can search for similar recent events
    if new_articles:
        valid_articles, invalid_articles = classify_batch(new_articles, conn=_db_conn)
    else:
        valid_articles, invalid_articles = [], []

    # Separate cache-hit articles (verdict already known) from articles that need LLM analysis
    cache_hit_articles = [a for a in valid_articles if a.get("_cache_hit")]
    valid_articles = reanalysis_articles + [a for a in valid_articles if not a.get("_cache_hit")]

    # Mark partner submissions that were rejected by classifier
    for a in invalid_articles:
        if a.get("_from_submission") and a.get("_submission_id"):
            try:
                mark_submission_rejected(a["_submission_id"], "rejected_invalid")
                logger.info("Submission %s rejected by classifier.", a["_submission_id"])
            except Exception as exc:
                logger.warning("Could not mark submission rejected: %s", exc)

    if cache_hit_articles:
        _write_cache_hits(cache_hit_articles)

    valid_count = len(valid_articles) + len(cache_hit_articles)
    invalid_count = len(invalid_articles)

    def _empty_report(analyzed=0, neutral=0, scored=0, saved=0, events=None):
        report(
            total_collected=total_collected,
            total_new=total_new,
            total_classified=total_classified,
            valid_count=valid_count,
            invalid_count=invalid_count,
            analyzed_count=analyzed,
            neutral_count=neutral,
            scored_count=scored,
            saved_count=saved,
            events=events or [],
        )

    if not valid_articles and not b_only_backlog:
        logger.info("No valid articles found. Pipeline complete.")
        _empty_report()
        set_last_run(datetime.now(tz=timezone.utc))
        return 0

    # Dry-run: stop before LLM-heavy analyst/reconciler/sentinel phases
    if args.dry_run:
        logger.info("[DRY-RUN] Stopping after classification (skipping analysts/reconciler/sentinel/writer).")
        _empty_report()
        return 0

    # === Phase 3/8: ANALYST A + ANALYST B (parallel) ===
    logger.info("=== Phase 3/8: ANALYSTS A+B in parallel (%d valid articles) ===", valid_count)
    results_a: list[dict] = []
    results_b: list[dict] = []
    b_only_articles: list[dict] = list(b_only_backlog)
    try:
        if valid_articles:
            results_a, results_b = _run_analysts_parallel(valid_articles)
    finally:
        # Even on a crash: the A rejections already made are recorded (with no
        # B verdict they wait in 'awaiting_b' instead of being re-analysed).
        b_only_articles += _route_analyst_rejections(valid_articles, results_b)

    # BURN/MINT chosen by Cyril on a rejection card: written in his direction
    # now, kept out of the reconciler, Sentinel and scorer
    pinned_articles = [a for a in reanalysis_articles if a.get("_human_direction")]
    if pinned_articles:
        pinned_links = {a.get("link", "") for a in pinned_articles}
        pinned_saved = write_batch(_pinned_events(pinned_articles, results_a, results_b))
        logger.info("Human BURN/MINT choices: %d of %d written.", pinned_saved, len(pinned_articles))
        results_a = [r for r in results_a if r["article"].get("link", "") not in pinned_links]
        results_b = [r for r in results_b if r["article"].get("link", "") not in pinned_links]

    # Merge by URL — both analysts must have spoken
    ab_pairs = _merge_ab_by_url(results_a, results_b) + _b_only_pairs(b_only_articles)

    def _close_reanalysis() -> None:
        # Every human-validated article leaves the run with an outcome: event
        # written, or back in the human queue (and in review_queue.json).
        if reanalysis_articles:
            _db_module.settle_reanalysis(reanalysis_articles)
        if b_only_articles:
            logger.info("B-only rows: %s", _db_module.settle_b_only(b_only_articles))
        if reanalysis_articles or b_only_articles:
            export_events()

    if not ab_pairs:
        logger.info("No A/B pairs to reconcile. Pipeline complete.")
        _close_reanalysis()
        _empty_report()
        set_last_run(datetime.now(tz=timezone.utc))
        return 0

    # === Phase 4/8: RECONCILER ===
    logger.info("=== Phase 4/8: RECONCILER (%d pairs) ===", len(ab_pairs))
    reconciled_events = reconcile_batch(ab_pairs)

    # B-only articles the reconciler turned NEUTRAL: decided, settled as such
    for e in reconciled_events:
        if e["article"].get("_b_only") and e["analysis"].get("decision", "NEUTRAL") == "NEUTRAL":
            e["article"]["_b_only_neutral"] = True

    # Drop NEUTRAL verdicts here (same as old pipeline — the analyst-level NEUTRAL filter)
    actionable_events = [
        e for e in reconciled_events
        if e["analysis"].get("decision", "NEUTRAL") != "NEUTRAL"
    ]
    neutral_count = len(reconciled_events) - len(actionable_events)
    analyzed_count = len(actionable_events)
    logger.info(
        "Reconciler output: %d actionable, %d neutral (dropped).",
        analyzed_count, neutral_count,
    )

    if not actionable_events:
        _close_reanalysis()
        _empty_report(analyzed=0, neutral=neutral_count)
        set_last_run(datetime.now(tz=timezone.utc))
        return 0

    # === Phase 5/8: SENTINEL ===
    logger.info("=== Phase 5/8: SENTINEL (%d events) ===", len(actionable_events))
    sentinel_events = sentinel_check(actionable_events)

    # === Phase 6/8: SCORER ===
    logger.info("=== Phase 6/8: SCORER (%d events) ===", len(sentinel_events))
    scored_events = score_batch(sentinel_events)
    scored_count = len(scored_events)
    # B-only articles the scorer dropped as NEUTRAL: decided as well
    scored_links = {e["article"].get("link") for e in scored_events}
    for e in sentinel_events:
        if e["article"].get("_b_only") and e["article"].get("link") not in scored_links:
            e["article"]["_b_only_neutral"] = True

    # === Phase 7/8: WRITER (routes to Solana or review_queue) ===
    logger.info("=== Phase 7/8: WRITER (%d events) ===", scored_count)
    saved_count = write_batch(scored_events)

    # --- Update submission lifecycle for partner-submitted articles ---
    _update_submission_lifecycle(scored_events)

    # --- Human-validated articles: event written, or back to the human queue ---
    if reanalysis_articles:
        _db_module.settle_reanalysis(reanalysis_articles)
    # --- A rejections that followed Analyst B: event written, or retried ---
    if b_only_articles:
        logger.info("B-only rows: %s", _db_module.settle_b_only(b_only_articles))

    # --- Export JSON for frontend ---
    export_events()

    # === Phase 8/8: REPORTER ===
    logger.info("=== Phase 8/8: REPORTER ===")
    report(
        total_collected=total_collected,
        total_new=total_new,
        total_classified=total_classified,
        valid_count=valid_count,
        invalid_count=invalid_count,
        analyzed_count=analyzed_count,
        neutral_count=neutral_count,
        scored_count=scored_count,
        saved_count=saved_count,
        events=scored_events,
    )

    set_last_run(datetime.now(tz=timezone.utc))
    logger.info("=== CARBON WORLD Pipeline finished (exit 0) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
