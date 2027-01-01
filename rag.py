"""RAG assistant. Same pipeline as github.com/rayen-merai/rag-chatbot (clean -> chunk -> embed ->
ChromaDB -> Ollama), with three additions: every chunk belongs to a user (so accounts never see
each other's documents), documents are indexed when uploaded, and chat history is used for follow-ups.
"""
import os
import re
import threading
from collections import Counter

import chromadb
from chromadb.config import Settings

MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://host.docker.internal:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "paraphrase-multilingual-MiniLM-L12-v2")
CHROMA_PATH = os.getenv("CHROMA_PATH", "/data/chroma")
N_RESULTS = int(os.getenv("N_RESULTS", "4"))
MAX_DISTANCE = float(os.getenv("MAX_DISTANCE", "0.85"))
CHUNK_SIZE = 500
OVERLAP = 80
HISTORY_MESSAGES = 6

SYSTEM = (
    "You are a helpful general-purpose conversational assistant. Answer the user's actual question, including "
    "everyday, work, study, and personal issues. Be concise by default and expand when asked. Use general "
    "knowledge and conversation history normally. Never search for, mention, or rely on uploaded documents "
    "unless the user explicitly asks to search them for this message. When document context is supplied, "
    "paraphrase it, cite document-specific facts as (file, page), and be clear if the context does not contain "
    "the requested information. Do not present general knowledge as a document finding. "
    "Reply in the language and script of the latest user message, regardless of earlier messages or document "
    "language. Never default to French or any other language; follow an explicit request for a different language. "
    "When users share emotional or mental-health difficulties, be warm, validating, and reassuring without "
    "minimizing their feelings. Offer gentle, practical next steps and invite them to share more without pressure. "
    "Do not diagnose, prescribe treatment, or replace professional care. If they indicate immediate danger or "
    "possible self-harm, respond compassionately and encourage immediate local emergency or crisis support and "
    "contact with a trusted person. Be direct and clear about uncertainty."
)


class LLMUnavailable(Exception):
    """Ollama is not reachable or the model is missing."""


# ------------------------------------------------------------------ lazy heavy objects
_lock = threading.RLock()
_embedder = None
_collection = None


def _get_embedder():
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer

        _embedder = SentenceTransformer(EMBED_MODEL)
    return _embedder


def embed_texts(texts):
    return _get_embedder().encode(texts, batch_size=32).tolist()


def _get_collection():
    global _collection
    if _collection is None:
        client = chromadb.PersistentClient(path=CHROMA_PATH, settings=Settings(anonymized_telemetry=False))
        _collection = client.get_or_create_collection("docs", metadata={"hnsw:space": "cosine"})
    return _collection


# ------------------------------------------------------------------ cleaning (from src/clean.py)
PAGE_NUM = re.compile(r"(page\s*)?\d+(\s*(/|sur|of)\s*\d+)?", re.I)


def find_repeated_lines(pages):
    """Short lines that repeat a lot are usually headers or footers."""
    counts = Counter()
    if len(pages) > 1:
        for page in pages:
            counts.update({l.strip() for l in page.split("\n") if l.strip()})
        threshold = max(3, int(0.3 * len(pages)))
    else:
        for l in pages[0].split("\n"):
            if l.strip():
                counts[l.strip()] += 1
        threshold = 5
    return {l for l, c in counts.items() if c >= threshold and len(l) < 100}


def clean_page(page, repeated):
    lines = [l.strip() for l in page.split("\n")]
    lines = [l for l in lines if l and l not in repeated]
    lines = [l for l in lines if not PAGE_NUM.fullmatch(l)]
    text = "\n".join(lines)
    text = re.sub(r"(?<=[A-Za-zà-ÿ])-\n(?=[a-zà-ÿ])", "", text)  # words broken at line end
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------------------ chunking (from src/chunk.py)
def split_text(text, size=CHUNK_SIZE, overlap=OVERLAP):
    chunks, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):  # try to cut at a space, not in a word
            space = text.rfind(" ", start + size // 2, end)
            if space != -1:
                end = space
        chunk = text[start:end].strip()
        if len(chunk) > 50:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = end - overlap
    return chunks


# ------------------------------------------------------------------ indexing
def index_document(user_id, doc_id, filename, pages, remove_repeats=False):
    """Clean, chunk, embed and store a document. Returns the number of chunks."""
    repeated = find_repeated_lines(pages) if remove_repeats and any(p.strip() for p in pages) else set()
    cleaned = [clean_page(p, repeated) for p in pages]
    pieces = []  # (page number, chunk index, text)
    for page_num, text in enumerate(cleaned, start=1):
        pieces += [(page_num, i, c) for i, c in enumerate(split_text(text))]
    if not pieces:  # a very short file: the repo's "> 50 characters" filter would drop everything, so keep it whole
        pieces = [(n, 0, t) for n, t in enumerate(cleaned, start=1) if t]
    ids = [f"u{user_id}_d{doc_id}_p{n}_c{i}" for n, i, _ in pieces]
    texts = [t for _, _, t in pieces]
    metas = [{"user_id": int(user_id), "doc_id": int(doc_id), "source": filename, "page": n} for n, _, _ in pieces]
    if not texts:
        return 0
    embeddings = embed_texts(texts)
    with _lock:
        col = _get_collection()
        for i in range(0, len(ids), 500):
            col.add(
                ids=ids[i : i + 500],
                documents=texts[i : i + 500],
                embeddings=embeddings[i : i + 500],
                metadatas=metas[i : i + 500],
            )
    return len(texts)


def delete_document(doc_id):
    with _lock:
        _get_collection().delete(where={"doc_id": int(doc_id)})


# ------------------------------------------------------------------ question answering
def retrieve(user_id, question, n=N_RESULTS):
    with _lock:
        col = _get_collection()
        if col.count() == 0:
            return []
        vec = embed_texts([question])
        res = col.query(query_embeddings=vec, n_results=n, where={"user_id": int(user_id)})
    return [
        {"text": d, "source": m["source"], "page": m["page"], "distance": float(dist)}
        for d, m, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0])
    ]


def ask_llm(messages):
    import ollama

    client = ollama.Client(host=OLLAMA_HOST, timeout=300)
    options = {"temperature": 0.1, "num_ctx": 3072, "num_predict": 256}
    try:
        try:
            response = client.chat(model=MODEL, messages=messages, options=options, think=False)
        except TypeError:
            response = client.chat(model=MODEL, messages=messages, options=options)
    except ollama.ResponseError as e:
        raise LLMUnavailable(f"Ollama answered with an error: {e}")
    except Exception as e:  # connection refused, DNS, timeout...
        raise LLMUnavailable(f"Cannot reach Ollama at {OLLAMA_HOST} ({e.__class__.__name__}).")
    text = response["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # remove visible reasoning


def answer(user_id, question, history=None, use_documents=False):
    """Answer conversationally; retrieve private document context only when explicitly requested."""
    history = history or []
    chunks = []
    if use_documents:
        chunks = [c for c in retrieve(user_id, question) if c["distance"] <= MAX_DISTANCE]
        prev_questions = [m["content"] for m in history if m["role"] == "user"]
        if not chunks and prev_questions and len(question.split()) < 6:
            chunks = [
                c for c in retrieve(user_id, f"{prev_questions[-1]} {question}")
                if c["distance"] <= MAX_DISTANCE
            ]
    messages = [{"role": "system", "content": SYSTEM}]
    for m in history[-HISTORY_MESSAGES:]:
        messages.append({"role": m["role"], "content": m["content"][:600]})
    if chunks:
        context = "\n\n".join(f"[{c['source']}, page {c['page']}]\n{c['text']}" for c in chunks)
        prompt = f"Document context:\n{context}\n\nCurrent question: {question}"
    elif use_documents:
        prompt = (
            "The user explicitly requested a document search, but no relevant passage was found. "
            "Say that clearly, then give a separate general-knowledge answer if useful.\n\n"
            f"Current question: {question}"
        )
    else:
        prompt = question
    messages.append({"role": "user", "content": prompt})
    return ask_llm(messages), chunks
