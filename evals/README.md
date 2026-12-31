# Big-one Retrieval Evaluation Harness

Evaluates Big-one's hybrid retrieval pipeline (**BM25** vs. **Semantic LanceDB** vs. **Hybrid RRF**) using the exact production code paths (`Bm25Search`, `SemanticSearch`, `HybridSearch`, `retrive_docs`).

> Note: Big-one is a retrieval engine (no LLM generation stage yet), so this evaluates **retrieval quality and latency** (`Hit@1/3/5`, `Recall@3/5`, `Precision@5`, `MRR@5`, graded `NDCG@5`, negative/out-of-scope top-1 scores, and per-query failure breakdowns).

## Run on the Built-in Synthetic Golden Corpus (Isolated Temp DB)

Never touches your live `search.db` or `cache/lancedb/`:

```powershell
.\.venv\Scripts\python.exe -m evals.eval_retrieval --json-out evals/golden_results.json
```

Regenerate the 20-document corpus (`19` `.txt`/`.md` + `1` `.docx`):

```powershell
.\.venv\Scripts\python.exe -m evals.build_golden_corpus
```

## Run Against Your Own Real Documents (Read-Only)

Create a JSON file matching `evals/golden_dataset.json`:

```json
{
  "version": 1,
  "queries": [
    {
      "id": "my-01",
      "category": "exact_id",
      "query": "invoice 4481",
      "relevant": { "C:\\Users\\You\\Documents\\invoice_4481.pdf": 2 }
    }
  ]
}
```

Then run read-only:

```powershell
.\.venv\Scripts\python.exe -m evals.eval_retrieval --db search.db --lancedb cache/lancedb --dataset my_golden.json
```

Relevance grades: `2` = primary match, `1` = secondary relevant doc, omitted/`0` = irrelevant. Leave `relevant: {}` for negative/unanswerable queries.

