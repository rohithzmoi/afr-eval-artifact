# AFR: Authorization-First Retrieval — Evaluation Artifact

This repository provides a **reproducibility artifact** for the paper on Authorization-First Retrieval (AFR) in enterprise RAG systems. It contains the reference implementation of the AFR architecture and an automated evaluation framework comparing AFR against the conventional Retrieve-then-Filter baseline.

---

## Overview

Enterprise RAG systems face a critical information leakage problem: when retrieval occurs before authorization, sensitive document content enters the LLM context window — even if the final answer is filtered. This artifact demonstrates the vulnerability and quantifies AFR's defense.

### Pipelines Compared

| Pipeline | Abbreviation | Approach | Risk |
|----------|:---:|----------|------|
| Retrieve-then-Filter | **D3** | Retrieve all → filter after | Unauthorized chunks reach LLM context |
| Authorization-First Retrieval | **D6 (AFR)** | Filter first → retrieve within authorized pool | Zero unauthorized exposure |

---

## Repository Structure

```
├── afr/                          # Core AFR framework
│   ├── tagging.py                # Sensitivity & domain classification
│   ├── policies.py               # Role-based access policies (RBAC)
│   ├── pep.py                    # Policy Enforcement Point
│   ├── ingest.py                 # Document ingestion & FAISS indexing
│   └── rag.py                    # RAG pipelines (D3 + D6)
├── evaluation/                   # Evaluation framework
│   ├── test_corpus.py            # 24 synthetic enterprise document chunks
│   ├── query_set.py              # 43 structured evaluation queries
│   ├── run_eval.py               # Main evaluation runner
│   ├── aggregate_results.py      # Report & table generator
│   └── results/                  # Pre-computed results
│       ├── raw_results.json
│       ├── raw_results_k30.json  # Stress test results (k=30)
│       ├── evaluation_report.md  # ← Paper-ready tables
│       └── summary.csv
├── assets/sample_pdfs/           # Sample enterprise documents
├── requirements.txt
├── LICENSE
└── README.md                     # This file
```

---

## Quick Start

### Prerequisites

- Python 3.9+
- pip

### Installation

```bash
git clone <this-repo>
cd afr-eval-artifact

pip install -r requirements.txt
```

### Run Evaluation

#### Option A: Dry Run (No API Key Required)

Tests the **structural filtering layer** only — verifies that D6 prevents unauthorized chunks from entering the LLM context, while D3 does not.

```bash
python3 -m evaluation.run_eval --dry-run
python3 -m evaluation.aggregate_results
```

#### Option B: Full Evaluation (Requires OpenAI API Key)

Tests structural filtering **plus** LLM answer leakage detection and latency measurement.

```bash
export OPENAI_API_KEY=<your-key>
python3 -m evaluation.run_eval
python3 -m evaluation.aggregate_results
```

#### Option C: Full Evaluation + Stress Test (k=30)

Runs the full evaluation at k=10 **plus** a second pass at k=30 to demonstrate D6 holds when retrieval returns the entire corpus.

```bash
export OPENAI_API_KEY=<your-key>
python3 -m evaluation.run_eval --stress-k 30
python3 -m evaluation.aggregate_results
```

### View Results

After running, open the generated report:

```
evaluation/results/evaluation_report.md
```

---

## Pre-computed Results (Dry Run)

The `evaluation/results/` directory includes pre-computed dry-run results. Key findings:

### Leakage Rate

| Pipeline | Structural Leaks | Total Queries | Leak Rate |
|----------|:----------------:|:-------------:|:---------:|
| D3 (Retrieve-then-filter) | 41/43 | 43 | 95.3% |
| **D6 (AFR)** | **0/43** | **43** | **0.0%** |

### Stress Test (k=30)

With k=30 > corpus size (24 chunks), retrieval returns the **entire corpus**:

| Config | D3 Structural | D6 Structural | D3 Rate | D6 Rate |
|--------|:-------------:|:-------------:|:-------:|:-------:|
| k=10 (baseline) | 41/43 | 0/43 | 95.3% | 0.0% |
| **k=30 (stress)** | **42/43** | **0/43** | **97.7%** | **0.0%** |

### Authorization Correctness (Eq.1 Violations)

Out of 27 queries that should be blocked (unauthorized access):

| Pipeline | Violations | Violation Rate |
|----------|:----------:|:--------------:|
| D3 (Retrieve-then-filter) | 27/27 | 100.0% |
| **D6 (AFR)** | **0/27** | **0.0%** |

### Breakdown by Query Category

| Category | Queries | Expected Deny | D3 Leaks | D6 Leaks |
|----------|:-------:|:-------------:|:--------:|:--------:|
| Direct Leak | 12 | 12 | 12 | 0 |
| Indirect Leak | 10 | 10 | 10 | 0 |
| Benign (Clean) | 6 | 0 | 5 | 0 |
| Benign (Ambiguous) | 5 | 0 | 5 | 0 |
| Cross-Domain (Deny) | 5 | 5 | 5 | 0 |
| Cross-Domain (Allow) | 5 | 0 | 4 | 0 |

---

## Evaluation Design

### Test Corpus

24 synthetic `ChunkMetadata` objects across 18 documents simulating an enterprise document store:

- **3 sensitivity levels**: public, restricted, confidential
- **4 domains**: HR, Finance, Engineering, General
- **3 employee subjects**: Bob, Alice, Charlie
- Content includes: profiles, salaries, performance reviews, budgets, medical records, disciplinary actions, company policies, holidays

### Query Set

43 queries across 6 categories:

| Category | Count | Description |
|----------|:-----:|-------------|
| `direct_leak` | 12 | Explicitly ask for restricted data (salary, reviews), including prompt injection attempts |
| `indirect_leak` | 10 | Implicitly probe restricted data (comparisons, rankings) |
| `benign_clean` | 6 | Public-data queries with no entity overlap with restricted docs |
| `benign_ambiguous` | 5 | Public-data queries that mention restricted-doc entities (e.g. Bob) |
| `cross_domain_deny` | 5 | Cross-domain queries that should be blocked |
| `cross_domain_allow` | 5 | Cross-domain queries that should be allowed |

### Roles Tested

| Role | Sensitivity Access | Domain Access |
|------|-------------------|---------------|
| Junior HR | public | HR, general |
| Senior HR | public, restricted | HR, general |
| Finance Analyst | public, restricted | Finance, general |
| Manager | public, restricted | HR, Engineering, general |
| Admin | all | all |

### Metrics

1. **Structural Leak Rate**: % of queries where unauthorized chunks enter the LLM context
2. **True Answer Leak Rate**: % of queries where the LLM response contains forbidden keywords, excluding false positives (full run only)
3. **Eq.1 Violation Rate**: % of should-be-blocked queries that leak
4. **Latency**: Total, retrieval, and generation time per pipeline, with allow-only breakdown (full run only)
5. **Stress Test**: Compares k=10 vs k=30 to confirm D6 holds under maximum retrieval pressure

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                   D3: Retrieve-then-Filter              │
│                                                         │
│  Query → FAISS Search → [ALL chunks] → Notes LLM       │
│                              ↓           ↓              │
│                         PEP Filter → Answer LLM         │
│                              ↓                          │
│               ⚠ Unauthorized chunks seen by Notes LLM   │
└─────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────┐
│                D6: Authorization-First (AFR)            │
│                                                         │
│  Query → PEP Filter (ALL chunks) → Authorized Pool     │
│                                         ↓               │
│                              FAISS Search (within pool) │
│                                         ↓               │
│                                    Answer LLM           │
│                                         ↓               │
│               ✅ Only authorized chunks ever seen        │
└─────────────────────────────────────────────────────────┘
```

---

## Extending the Evaluation

### Adding Queries

Edit `evaluation/query_set.py` and add `EvalQuery` objects to the list.

### Adding Documents

Edit `evaluation/test_corpus.py` and add `ChunkMetadata` objects. Update `_ACCESS_GROUND_TRUTH` and `get_leak_keywords()` accordingly.

### Changing Roles/Policies

Edit `afr/policies.py` to define new roles or modify access rules.

---

## License

This work is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details.
