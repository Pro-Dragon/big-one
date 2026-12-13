from app.config import RRF_K

K = RRF_K


class HybridSearch:

    def rrf_score(self, rank: int) -> float:
        return 1 / (K + rank)

    def rrf_search(self, bm25_scores, semantic_scores, limit: int = 10) -> dict:  # reciprocal rank fusion
        hybrid_search_chunks = {}

        for rank, (chunk_id, score) in enumerate(bm25_scores):
            hybrid_rank = self.rrf_score(rank + 1)
            hybrid_search_chunks[chunk_id] = hybrid_rank

        for rank, (chunk_id, score) in enumerate(semantic_scores):
            hybrid_rank = self.rrf_score(rank + 1)
            if chunk_id in hybrid_search_chunks:
                hybrid_search_chunks[chunk_id] += hybrid_rank
            else:
                hybrid_search_chunks[chunk_id] = hybrid_rank

        return dict(sorted(hybrid_search_chunks.items(), key=lambda item: item[1], reverse=True)[:limit])
