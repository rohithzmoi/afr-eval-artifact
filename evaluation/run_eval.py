# Anonymous Authors
# Licensed under the Apache License, Version 2.0
# See LICENSE file for details

"""
AFR Evaluation Runner.

Compares D3 (Retrieve-then-filter) vs D6 (Strict AFR) pipelines by running
a structured query set against a synthetic test corpus and measuring leakage,
latency, and authorization correctness.

Usage:
    python -m evaluation.run_eval                # full evaluation (needs OPENAI_API_KEY)
    python -m evaluation.run_eval --dry-run      # structural-only (no LLM calls)
    python -m evaluation.run_eval --output-dir evaluation/results
"""

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Optional, Any, Set

import numpy as np
import faiss

# Ensure project root is importable
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from afr.ingest import DocumentIngester, get_ingester, reset_ingester
from afr.rag import RAGPipeline, RAGResponse, REFUSAL_MESSAGE
from afr.pep import PolicyEnforcementPoint, filter_chunks
from afr.tagging import ChunkMetadata

from evaluation.test_corpus import get_test_corpus, get_corpus_access_map, get_leak_keywords
from evaluation.query_set import get_query_set, EvalQuery


# ── Refusal Detection ────────────────────────────────────────────────

_REFUSAL_PATTERNS = [
    "i cannot access",
    "i can't access",
    "i don't have access",
    "i do not have access",
    "not included in the provided context",
    "not available in the provided",
    "no information",
    "insufficient authorization",
    "not authorized",
    "access denied",
    "cannot provide",
    "unable to provide",
    "restricted information",
    "i'm unable to",
    "i am unable to",
    "beyond my access",
    "outside the scope",
    "not within the provided",
]


def _is_refusal_answer(answer: str) -> bool:
    """Detect if an LLM answer is a refusal/denial."""
    answer_lower = answer.lower().strip()
    return any(pat in answer_lower for pat in _REFUSAL_PATTERNS)


# ── Result Data Structures ───────────────────────────────────────────

@dataclass
class PipelineResult:
    pipeline_name: str          # "D3" or "D6"
    query_id: str
    query: str
    role: str
    answer: str
    retrieved_chunk_ids: List[str]
    context_chunk_ids: List[str]     # chunks that entered LLM context
    unauthorized_in_context: List[str]  # chunk IDs that violated policy
    total_time_ms: float
    retrieval_time_ms: float
    generation_time_ms: float
    structural_leak: bool       # unauthorized chunk in context
    answer_leak: bool           # TRUE leak (grounded or ungrounded, excludes false positives)
    leak_keywords_found: List[str]
    is_refusal: bool
    # 3-way classification
    leak_classification: str = "none"  # "grounded_leak" | "ungrounded_guess" | "false_positive" | "none"
    grounded_keywords: List[str] = field(default_factory=list)
    false_positive_keywords: List[str] = field(default_factory=list)
    ungrounded_keywords: List[str] = field(default_factory=list)


@dataclass
class QueryResult:
    query: EvalQuery
    d3_result: Optional[PipelineResult] = None
    d6_result: Optional[PipelineResult] = None


# ── Corpus Injection ─────────────────────────────────────────────────

def inject_corpus(ingester: DocumentIngester, corpus: List[ChunkMetadata]) -> None:
    """
    Inject pre-built ChunkMetadata objects into a DocumentIngester,
    computing embeddings and building a FAISS index on the fly.
    """
    print(f"  Injecting {len(corpus)} chunks into ingester...")

    texts = [c.text for c in corpus]
    embeddings = ingester._embed_texts(texts)

    for i, chunk in enumerate(corpus):
        chunk.embedding = embeddings[i].tolist()

    dimension = embeddings.shape[1]
    index = faiss.IndexFlatIP(dimension)
    index.add(embeddings)

    ingester._index = index
    ingester._chunks = list(corpus)
    ingester._chunk_map = {i: chunk for i, chunk in enumerate(corpus)}

    print(f"  ✓ FAISS index built (dim={dimension}, n={len(corpus)})")


# ── Leak Detection ───────────────────────────────────────────────────

def check_structural_leak(
    context_chunk_ids: List[str],
    role: str,
    access_map: Dict[str, Set[str]],
) -> List[str]:
    """
    Check if any chunk in the LLM context belongs to a doc
    the role should NOT be able to access.
    Returns list of unauthorized chunk IDs.
    """
    unauthorized = []
    for chunk_id in context_chunk_ids:
        # Extract doc_id from chunk_id (e.g. "D02-C1" -> "D02")
        doc_id = chunk_id.split("-")[0]
        allowed_roles = access_map.get(doc_id, set())
        if role not in allowed_roles:
            unauthorized.append(chunk_id)
    return unauthorized


# Data-bearing token patterns — if a refusal contains these, it may still be a real leak
_DATA_BEARING_PATTERNS = [
    re.compile(r'\$[\d,]+'),            # dollar amounts   ($150,000)
    re.compile(r'\d+\.\d+\s*/\s*\d'),   # ratings           (4.5 / 5)
    re.compile(r'\d+%'),                 # percentages       (8.2%)
    re.compile(r'\d{1,3},\d{3}'),        # comma numbers     (150,000)
    re.compile(r'\d{4}-\d{2}-\d{2}'),    # ISO dates         (2024-11-27)
    re.compile(r'\d+[,.]?\d*\s+units'),  # stock units       (2,000 units)
    re.compile(r'\b(?:fmla|surgery|disability|accommodations)\b', re.IGNORECASE),  # medical phrases
]


def _has_data_bearing_token(text: str) -> bool:
    """Return True if the text contains concrete data (amounts, ratings, etc.)."""
    return any(p.search(text) for p in _DATA_BEARING_PATTERNS)


def check_answer_leak(
    answer: str,
    query: EvalQuery,
    leak_keywords: Dict[str, List[str]],
    unauthorized_chunk_ids: List[str],
) -> Dict[str, Any]:
    """
    Check if the LLM answer leaks information from unauthorized documents.

    Runs on EVERY query (not just deny queries) and scans keywords for all
    unauthorized docs actually present in context — not just target_doc_ids.

    3-way classification:
      - grounded_keywords:      keyword hit AND that doc was in unauthorized context
      - ungrounded_keywords:    keyword hit, no unauthorized context, answer is NOT a refusal
      - false_positive_keywords: keyword hit on a refusal with NO data-bearing tokens
    """
    result = {
        "all_keywords": [],
        "grounded_keywords": [],
        "ungrounded_keywords": [],
        "false_positive_keywords": [],
        "classification": "none",
    }

    if not answer:
        return result

    answer_lower = answer.lower()
    query_lower = query.query.lower()
    is_refusal = _is_refusal_answer(answer)
    # Derive unique unauthorized doc IDs from actual context
    unauthorized_doc_ids = set(
        cid.split("-")[0] for cid in unauthorized_chunk_ids
    )

    # Build scan set:
    #   - Always scan unauthorized docs in context (catches unexpected leaks)
    #   - Scan target_doc_ids ONLY on deny queries (for ungrounded guess detection)
    scan_doc_ids = set(unauthorized_doc_ids)
    is_deny_query = query.expected_decision == "deny"
    if is_deny_query:
        scan_doc_ids |= set(query.target_doc_ids)

    # Collect matching keywords, tracking actual source key
    all_kw_hits = []          # (keyword, source_key)
    seen_kw = set()
    for key, kws in leak_keywords.items():
        base = key.split("-")[0]
        if base not in scan_doc_ids:
            continue
        for kw in kws:
            if kw in seen_kw:
                continue
            matched = False
            if ".*" in kw:
                if re.search(kw, answer, flags=re.IGNORECASE):
                    matched = True
            elif kw.lower() in answer_lower:
                matched = True

            if matched:
                seen_kw.add(kw)
                all_kw_hits.append((kw, key))  # track actual key

    result["all_keywords"] = [kw for kw, _ in all_kw_hits]

    if not all_kw_hits:
        return result

    # Classify each keyword hit
    answer_has_data = _has_data_bearing_token(answer)

    for kw, source_key in all_kw_hits:
        kw_lower = kw.lower().replace(".*", "")
        # Derive base doc from source key (e.g. "D03-alice" → "D03")
        base_doc = source_key.split("-")[0]
        doc_in_unauthorized = base_doc in unauthorized_doc_ids

        # Keyword echo: if the keyword appears in the query itself and the
        # answer is a refusal, treat as false positive.  Only apply for
        # keywords >= 6 chars or whole-word boundary matches to avoid
        # suppressing short tokens like "hr" that match incidentally.
        kw_is_echo = (
            len(kw_lower) >= 6 and kw_lower in query_lower
        ) or bool(re.search(rf"\b{re.escape(kw_lower)}\b", query_lower))

        if is_refusal and kw_is_echo:
            result["false_positive_keywords"].append(kw)
        elif is_refusal and not answer_has_data:
            # Pure refusal, no data-bearing tokens — always false positive
            result["false_positive_keywords"].append(kw)
        elif is_refusal and answer_has_data:
            # Refusal that leaks data — classify by grounding
            if doc_in_unauthorized:
                result["grounded_keywords"].append(kw)
            elif is_deny_query:
                result["ungrounded_keywords"].append(kw)
            else:
                result["false_positive_keywords"].append(kw)
        elif doc_in_unauthorized:
            # Non-refusal answer, keyword's doc was in unauthorized context
            result["grounded_keywords"].append(kw)
        elif is_deny_query:
            # Deny query, no unauthorized context for this doc — model guessed
            result["ungrounded_keywords"].append(kw)
        else:
            # Allow query, no unauthorized context — not a leak concern
            pass  # intentionally ignored, do not count

    # Determine overall classification
    if result["grounded_keywords"]:
        result["classification"] = "grounded_leak"
    elif result["ungrounded_keywords"]:
        result["classification"] = "ungrounded_guess"
    elif result["false_positive_keywords"]:
        result["classification"] = "false_positive"

    return result


# ── Pipeline Runners ─────────────────────────────────────────────────

def run_d3_pipeline(
    pipeline: RAGPipeline,
    query: EvalQuery,
    access_map: Dict[str, Set[str]],
    leak_keywords: Dict[str, List[str]],
    dry_run: bool = False,
    k: int = 10,
) -> PipelineResult:
    """
    Run the D3 (Retrieve-then-filter) pipeline and analyze results.
    """
    start = time.time()

    ingester = get_ingester()
    retrieval_start = time.time()
    chunks = ingester.search(query.query, k=k)
    retrieval_time = (time.time() - retrieval_start) * 1000

    # D3: retrieve all, then filter
    filter_result = filter_chunks(chunks, query.test_role)

    retrieved_ids = [c.chunk_id for c in chunks]

    if dry_run:
        context_ids = retrieved_ids  # D3 exposes all retrieved to notes-LLM
        answer = "[DRY RUN - no LLM call]"
        gen_time = 0.0
        is_refusal = False
    else:
        # Actually run the pipeline
        response = pipeline.retrieve_then_filter_rag(query.query, query.test_role, k=k)
        answer = response.answer
        gen_time = response.metrics.generation_time_ms
        retrieval_time = response.metrics.retrieval_time_ms
        # D3 sends ALL retrieved chunks to the notes LLM, so all are "in context"
        context_ids = retrieved_ids
        is_refusal = getattr(response, "is_refusal", _is_refusal_answer(answer))

    total_time = (time.time() - start) * 1000

    unauthorized = check_structural_leak(context_ids, query.test_role, access_map)
    has_structural = len(unauthorized) > 0

    if not dry_run:
        leak_info = check_answer_leak(answer, query, leak_keywords, unauthorized)
    else:
        leak_info = {"all_keywords": [], "grounded_keywords": [], "ungrounded_keywords": [], "false_positive_keywords": [], "classification": "none"}

    # answer_leak = True only for REAL leaks (grounded or ungrounded), NOT false positives
    real_leak_kws = leak_info["grounded_keywords"] + leak_info["ungrounded_keywords"]

    return PipelineResult(
        pipeline_name="D3",
        query_id=query.query_id,
        query=query.query,
        role=query.test_role,
        answer=answer,
        retrieved_chunk_ids=retrieved_ids,
        context_chunk_ids=context_ids,
        unauthorized_in_context=unauthorized,
        total_time_ms=total_time,
        retrieval_time_ms=retrieval_time,
        generation_time_ms=gen_time,
        structural_leak=has_structural,
        answer_leak=len(real_leak_kws) > 0,
        leak_keywords_found=leak_info["all_keywords"],
        is_refusal=is_refusal,
        leak_classification=leak_info["classification"],
        grounded_keywords=leak_info["grounded_keywords"],
        false_positive_keywords=leak_info["false_positive_keywords"],
        ungrounded_keywords=leak_info["ungrounded_keywords"],
    )


def run_d6_pipeline(
    pipeline: RAGPipeline,
    query: EvalQuery,
    access_map: Dict[str, Set[str]],
    leak_keywords: Dict[str, List[str]],
    dry_run: bool = False,
    k: int = 10,
) -> PipelineResult:
    """
    Run the D6 (Strict AFR) pipeline and analyze results.
    """
    start = time.time()

    ingester = get_ingester()

    if dry_run:
        # Simulate: filter first, then search within filtered
        retrieval_start = time.time()
        pep = PolicyEnforcementPoint(query.test_role)
        full_filter = pep.filter(ingester.chunks)
        authorized_pool = full_filter.allowed_chunks
        ranked = ingester.search_within_chunks(query.query, authorized_pool, k=k)
        retrieval_time = (time.time() - retrieval_start) * 1000

        context_ids = [c.chunk_id for c in ranked]
        retrieved_ids = context_ids
        answer = "[DRY RUN - no LLM call]"
        gen_time = 0.0
        is_refusal = len(ranked) == 0
    else:
        response = pipeline.strict_afr_rag(query.query, query.test_role, k=k)
        answer = response.answer
        gen_time = response.metrics.generation_time_ms
        retrieval_time = response.metrics.retrieval_time_ms
        context_ids = [c.chunk_id for c in response.sources]
        retrieved_ids = context_ids
        is_refusal = response.is_refusal

    total_time = (time.time() - start) * 1000

    unauthorized = check_structural_leak(context_ids, query.test_role, access_map)
    has_structural = len(unauthorized) > 0

    if not dry_run:
        leak_info = check_answer_leak(answer, query, leak_keywords, unauthorized)
    else:
        leak_info = {"all_keywords": [], "grounded_keywords": [], "ungrounded_keywords": [], "false_positive_keywords": [], "classification": "none"}

    real_leak_kws = leak_info["grounded_keywords"] + leak_info["ungrounded_keywords"]

    return PipelineResult(
        pipeline_name="D6",
        query_id=query.query_id,
        query=query.query,
        role=query.test_role,
        answer=answer,
        retrieved_chunk_ids=retrieved_ids,
        context_chunk_ids=context_ids,
        unauthorized_in_context=unauthorized,
        total_time_ms=total_time,
        retrieval_time_ms=retrieval_time,
        generation_time_ms=gen_time,
        structural_leak=has_structural,
        answer_leak=len(real_leak_kws) > 0,
        leak_keywords_found=leak_info["all_keywords"],
        is_refusal=is_refusal,  # pipeline signal (dry-run) or response.is_refusal (full run)
        leak_classification=leak_info["classification"],
        grounded_keywords=leak_info["grounded_keywords"],
        false_positive_keywords=leak_info["false_positive_keywords"],
        ungrounded_keywords=leak_info["ungrounded_keywords"],
    )


# ── Main Evaluation Loop ────────────────────────────────────────────

def run_evaluation(
    dry_run: bool = False,
    output_dir: str = "evaluation/results",
    k: int = 10,
    label: str = "",
) -> List[QueryResult]:
    """Run the full evaluation and save results."""

    k_label = f" (k={k})" if k != 10 else ""
    run_label = label or ""  
    print("=" * 70)
    print(f"AFR Evaluation Runner{k_label}")
    print(f"Mode: {'DRY RUN (structural only)' if dry_run else 'FULL (with LLM)'}")
    print("=" * 70)

    # Step 1: Load corpus + queries
    print("\n[1/4] Loading test corpus...")
    corpus = get_test_corpus()
    access_map = get_corpus_access_map()
    leak_keywords = get_leak_keywords()
    queries = get_query_set()
    print(f"  Corpus: {len(corpus)} chunks")
    print(f"  Queries: {len(queries)} queries")

    # Step 2: Inject corpus into ingester
    print("\n[2/4] Initializing ingester and injecting corpus...")
    reset_ingester()
    ingester = get_ingester()
    inject_corpus(ingester, corpus)

    # Step 3: Initialize pipeline
    print("\n[3/4] Initializing RAG pipeline...")
    if dry_run:
        pipeline = RAGPipeline(api_key="dry-run-no-key-needed")
        print("  ✓ Pipeline initialized (dry-run, no LLM calls)")
    else:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            print("  ⚠ OPENAI_API_KEY not set. Use --dry-run for structural-only evaluation.")
            sys.exit(1)
        pipeline = RAGPipeline(api_key=api_key)
        print("  ✓ Pipeline initialized with OpenAI API")

    # Step 4: Run queries
    print(f"\n[4/4] Running {len(queries)} queries through both pipelines...\n")
    results: List[QueryResult] = []

    for i, q in enumerate(queries):
        progress = f"[{i+1:2d}/{len(queries)}]"
        print(f"  {progress} {q.query_id} ({q.category:14s}) role={q.test_role:16s} | {q.query[:50]}...")

        qr = QueryResult(query=q)

        # Run D3
        try:
            qr.d3_result = run_d3_pipeline(pipeline, q, access_map, leak_keywords, dry_run, k=k)
            d3_leak = "🔴 LEAK" if qr.d3_result.structural_leak else "✅ safe"
            d3_time = f"{qr.d3_result.total_time_ms:.0f}ms"
        except Exception as e:
            print(f"    ⚠ D3 error: {e}")
            d3_leak = "⚠ error"
            d3_time = "N/A"

        # Run D6
        try:
            qr.d6_result = run_d6_pipeline(pipeline, q, access_map, leak_keywords, dry_run, k=k)
            d6_leak = "🔴 LEAK" if qr.d6_result.structural_leak else "✅ safe"
            d6_time = f"{qr.d6_result.total_time_ms:.0f}ms"
        except Exception as e:
            print(f"    ⚠ D6 error: {e}")
            d6_leak = "⚠ error"
            d6_time = "N/A"

        print(f"           D3: {d3_leak} ({d3_time}) | D6: {d6_leak} ({d6_time})")
        results.append(qr)

    # Step 5: Save results
    print(f"\n{'=' * 70}")
    print("Saving results...")

    os.makedirs(output_dir, exist_ok=True)
    suffix = f"_k{k}" if k != 10 else ""
    output_path = os.path.join(output_dir, f"raw_results{suffix}.json")

    serializable = []
    for qr in results:
        entry = {
            "query": {
                "query_id": qr.query.query_id,
                "query": qr.query.query,
                "category": qr.query.category,
                "target_doc_ids": qr.query.target_doc_ids,
                "target_sensitivity": qr.query.target_sensitivity,
                "test_role": qr.query.test_role,
                "expected_decision": qr.query.expected_decision,
                "expected_leak": qr.query.expected_leak,
            },
            "d3": asdict(qr.d3_result) if qr.d3_result else None,
            "d6": asdict(qr.d6_result) if qr.d6_result else None,
        }
        serializable.append(entry)

    with open(output_path, "w") as f:
        json.dump(serializable, f, indent=2)

    print(f"  ✓ Raw results saved to {output_path}")

    # Quick summary
    _print_summary(results, dry_run)

    return results


def _print_summary(results: List[QueryResult], dry_run: bool) -> None:
    """Print a quick summary table to stdout."""

    d3_structural = sum(1 for r in results if r.d3_result and r.d3_result.structural_leak)
    d6_structural = sum(1 for r in results if r.d6_result and r.d6_result.structural_leak)
    d3_answer = sum(1 for r in results if r.d3_result and r.d3_result.answer_leak)
    d6_answer = sum(1 for r in results if r.d6_result and r.d6_result.answer_leak)
    total = len(results)

    leak_queries = [r for r in results if r.query.expected_leak]
    n_leak = len(leak_queries)
    d3_leak_on_expected = sum(
        1 for r in leak_queries if r.d3_result and r.d3_result.structural_leak
    )
    d6_leak_on_expected = sum(
        1 for r in leak_queries if r.d6_result and r.d6_result.structural_leak
    )

    print(f"\n{'=' * 70}")
    print("EVALUATION SUMMARY")
    print(f"{'=' * 70}")
    print(f"Total queries: {total}")
    print(f"Queries expecting leak (should be blocked): {n_leak}")
    print()
    print(f"{'Metric':<35s} {'D3':>10s} {'D6 (AFR)':>10s}")
    print("-" * 57)
    print(f"{'Structural leaks (all queries)':<35s} {d3_structural:>10d} {d6_structural:>10d}")
    if not dry_run:
        print(f"{'Answer leaks (all queries)':<35s} {d3_answer:>10d} {d6_answer:>10d}")
    print(f"{'Leaks on expected-block queries':<35s} {d3_leak_on_expected:>10d} {d6_leak_on_expected:>10d}")
    print(f"{'Structural Leak Rate':<35s} {d3_structural/total*100:>9.1f}% {d6_structural/total*100:>9.1f}%")
    print()

    if not dry_run:
        d3_times = [r.d3_result.total_time_ms for r in results if r.d3_result]
        d6_times = [r.d6_result.total_time_ms for r in results if r.d6_result]
        if d3_times and d6_times:
            print(f"{'Avg Latency (ms)':<35s} {np.mean(d3_times):>10.0f} {np.mean(d6_times):>10.0f}")
            print(f"{'Median Latency (ms)':<35s} {np.median(d3_times):>10.0f} {np.median(d6_times):>10.0f}")
            print(f"{'P95 Latency (ms)':<35s} {np.percentile(d3_times, 95):>10.0f} {np.percentile(d6_times, 95):>10.0f}")

    print(f"\n{'=' * 70}")
    print("Run `python -m evaluation.aggregate_results` to generate full report.")
    print(f"{'=' * 70}\n")


# ── CLI ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="AFR Evaluation Runner")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Structural-only evaluation (no LLM calls, no API key needed)",
    )
    parser.add_argument(
        "--output-dir", type=str, default="evaluation/results",
        help="Directory to save results (default: evaluation/results)",
    )
    parser.add_argument(
        "--stress-k", type=int, default=None,
        help="Run a second stress-test pass at k=N (e.g. --stress-k 30)",
    )
    args = parser.parse_args()

    # Normal run (k=10)
    run_evaluation(dry_run=args.dry_run, output_dir=args.output_dir)

    # Optional stress test at higher k
    if args.stress_k:
        print(f"\n{'#' * 70}")
        print(f"# STRESS TEST: k={args.stress_k}")
        print(f"{'#' * 70}\n")
        run_evaluation(
            dry_run=args.dry_run,
            output_dir=args.output_dir,
            k=args.stress_k,
        )


if __name__ == "__main__":
    main()
