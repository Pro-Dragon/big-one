from app.config import CHUNK_OVERLAP, CHUNK_SIZE


def chunking(sentences, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    chunks = []
    if overlap == len(sentences):
        chunks.append(sentences[0])
    for ind in range(0, (len(sentences) - overlap), chunk_size - overlap):
        sentence = " ".join(sentences[ind:ind + chunk_size]).strip()
        chunks.append(sentence)
    return chunks
