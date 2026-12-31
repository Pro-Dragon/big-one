from app.config import CHUNK_OVERLAP, CHUNK_SIZE


def chunking(sentences, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError(f"overlap ({overlap}) must be in [0, chunk_size={chunk_size})")
    if not sentences:
        return []
    if len(sentences) <= chunk_size:
        single = " ".join(sentences).strip()
        return [single] if single else []

    step = chunk_size - overlap
    chunks = []
    for ind in range(0, len(sentences) - overlap, step):
        sentence = " ".join(sentences[ind : ind + chunk_size]).strip()
        if sentence:
            chunks.append(sentence)
    return chunks
