from app.config import RRF_K

K = RRF_K


class HybridSearch:

    def rrf_score(self, rank: int) -> float:
        return 1 / (K + rank)

    def rrf_search(self, bm25_scores, semantic_scores, limit: int = 10) -> dict:  # reciprocal rank fusion
        if limit <= 0:
            return {}
        hybrid_search_chunks: dict = {}

        seen_bm25 = set()
        bm25_rank = 0
        for chunk_id, _score in bm25_scores:
            if chunk_id in seen_bm25:
                continue
            seen_bm25.add(chunk_id)
            bm25_rank += 1
            hybrid_search_chunks[chunk_id] = self.rrf_score(bm25_rank)

        seen_sem = set()
        sem_rank = 0
        for chunk_id, _score in semantic_scores:
            if chunk_id in seen_sem:
                continue
            seen_sem.add(chunk_id)
            sem_rank += 1
            hybrid_rank = self.rrf_score(sem_rank)
            if chunk_id in hybrid_search_chunks:
                hybrid_search_chunks[chunk_id] += hybrid_rank
            else:
                hybrid_search_chunks[chunk_id] = hybrid_rank

        return dict(sorted(hybrid_search_chunks.items(), key=lambda item: item[1], reverse=True)[:limit])

    def rrf_search_docs(
        self,
        bm25_scores,
        semantic_scores,
        chunk_to_doc: dict[int, int],
        limit: int = 10,
        *,
        bm25_weight: float = 1.0,
        semantic_weight: float = 1.0,
    ) -> dict[int, float]:
        """Document-level weighted RRF fusion.

        Collapses each ranked list to the best (highest-ranked) chunk per
        ``document_id`` BEFORE computing RRF scores, so a document whose best
        BM25 chunk differs from its best semantic chunk still receives the
        dual-match bonus. Returns ``{best_chunk_id: fused_score}``.
        """
        if limit <= 0:
            return {}

        def _best_per_doc(ranked_pairs) -> list[tuple[int, int]]:
            seen: set[int] = set()
            collapsed: list[tuple[int, int]] = []
            for raw_cid, _score in ranked_pairs:
                cid = int(raw_cid)
                doc_id = chunk_to_doc.get(cid)
                if doc_id is None or doc_id in seen:
                    continue
                seen.add(doc_id)
                collapsed.append((doc_id, cid))
            return collapsed

        doc_scores: dict[int, float] = {}
        doc_best_chunk: dict[int, int] = {}

        if bm25_weight != 0.0:
            for rank, (doc_id, cid) in enumerate(_best_per_doc(bm25_scores)):
                doc_scores[doc_id] = doc_scores.get(doc_id, 0.0) + (
                    bm25_weight * self.rrf_score(rank + 1)
                )
                doc_best_chunk.setdefault(doc_id, cid)

        if semantic_weight != 0.0:
            for rank, (doc_id, cid) in enumerate(_best_per_doc(semantic_scores)):
                doc_scores[doc_id] = doc_scores.get(doc_id, 0.0) + (
                    semantic_weight * self.rrf_score(rank + 1)
                )
                # Keep the BM25 best chunk when already present; otherwise store semantic's.
                doc_best_chunk.setdefault(doc_id, cid)

        ranked_docs = sorted(doc_scores.items(), key=lambda item: item[1], reverse=True)
        return {
            doc_best_chunk[doc_id]: score
            for doc_id, score in ranked_docs[:limit]
        }
