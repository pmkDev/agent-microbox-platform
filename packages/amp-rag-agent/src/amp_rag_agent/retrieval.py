"""Retrieval: which postings answer a question, best first.

Two rankings are combined, each scaled to 0..1 over its candidates and weighted
(:data:`LEXICAL_WEIGHT` for BM25, the rest for the embedding):

- **BM25** over the words of each posting: exact terms such as a reference number, a
  company or a town.
- **A hashed character n-gram embedding** (:class:`HashingEmbedder`) in a vector store:
  German compounds and inflections (``Softwareentwickler``, ``Entwickler:in``) share
  most of their n-grams, so they meet where whole words do not.

The embedding needs no model file, no network and no randomness: the same text gives the
same vector on every machine, so the T1 eval is reproducible without an API key. The
vector store is an interface (:class:`VectorStore`): in process for T1, pgvector in
deployment, with the same contract. Why not a neural embedding model: see the package
README.
"""

import hashlib
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from amp_corpus import Posting

_WORD = re.compile(r"[^\W_]+")
#: Words too common to tell postings apart, in both corpus languages (after folding).
_STOP_WORD_LIST = """
    a an and are as at be by can do does for from has have how i in is it its job jobs of on
    or our posting postings role roles the there this to us we what which who with you your
    aber als am an auf aus bei bis das dass dem den der des die du ein eine einem einen
    einer es fur gibt hat ich ihr ihre im in ist mit nach oder sie sind stelle stellen und
    uns von welche welcher welches wie wir zu zum zur
"""
_STOP_WORDS = frozenset(_STOP_WORD_LIST.split())
#: How much BM25 counts against the embedding when the two scores are combined.
LEXICAL_WEIGHT = 0.7
_CANDIDATES = 50


def fold(text: str) -> str:
    """Case- and accent-folded text: ``Haselbrück`` and ``haselbruck`` compare equal."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().replace("ß", "ss"))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def words(text: str) -> list[str]:
    """The folded words of ``text``, without stop words."""
    return [w for w in _WORD.findall(fold(text)) if w not in _STOP_WORDS]


@dataclass(frozen=True)
class Hit:
    """A posting and how well it matches; higher is better."""

    posting_id: str
    score: float


class Embedder(Protocol):
    """Turns text into a vector of ``dimensions`` floats."""

    @property
    def dimensions(self) -> int: ...

    def embed(self, text: str) -> list[float]: ...


class HashingEmbedder:
    """Character n-grams of every word, hashed into a fixed number of dimensions.

    Each word ``w`` contributes ``<w>`` itself and its n-grams of ``ngram_sizes`` letters
    (with ``<`` and ``>`` marking the word's ends). A feature goes to the dimension and
    sign given by its BLAKE2b hash, counts are dampened with ``log1p`` and the vector is
    scaled to unit length, so the dot product of two vectors is their cosine similarity.
    """

    def __init__(self, dimensions: int = 1024, ngram_sizes: Sequence[int] = (3, 4, 5)) -> None:
        if dimensions < 1:
            raise ValueError("dimensions must be positive")
        self._dimensions = dimensions
        self._sizes = tuple(ngram_sizes)

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _features(self, text: str) -> Iterable[str]:
        for word in words(text):
            marked = f"<{word}>"
            yield marked
            for size in self._sizes:
                for start in range(len(marked) - size + 1):
                    yield marked[start : start + size]

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self._dimensions
        for feature, count in Counter(self._features(text)).items():
            digest = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest())
            sign = 1.0 if digest & 1 else -1.0
            vector[(digest >> 1) % self._dimensions] += sign * math.log1p(count)
        norm = math.sqrt(sum(x * x for x in vector))
        return vector if norm == 0 else [x / norm for x in vector]


class VectorStore(Protocol):
    """Posting vectors by posting id; :meth:`nearest` ranks by cosine similarity.

    Vectors are unit length (as :class:`HashingEmbedder` makes them), so cosine
    similarity is the dot product. Upserting a posting id again replaces its vector.
    """

    @property
    def dimensions(self) -> int: ...

    def upsert(self, items: Iterable[tuple[str, Sequence[float]]]) -> None: ...

    def nearest(self, vector: Sequence[float], k: int) -> list[Hit]: ...

    def __len__(self) -> int: ...


class InMemoryVectorStore:
    """A vector store in process memory, searched exhaustively: the T1 store."""

    def __init__(self, dimensions: int) -> None:
        self._dimensions = dimensions
        self._vectors: dict[str, tuple[float, ...]] = {}

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def upsert(self, items: Iterable[tuple[str, Sequence[float]]]) -> None:
        for posting_id, vector in items:
            if len(vector) != self._dimensions:
                raise ValueError(
                    f"{posting_id}: {len(vector)} dimensions, the store has {self._dimensions}"
                )
            self._vectors[posting_id] = tuple(vector)

    def nearest(self, vector: Sequence[float], k: int) -> list[Hit]:
        scored = [
            Hit(posting_id, sum(a * b for a, b in zip(stored, vector, strict=True)))
            for posting_id, stored in self._vectors.items()
        ]
        scored.sort(key=lambda hit: (-hit.score, hit.posting_id))
        return scored[:k]

    def __len__(self) -> int:
        return len(self._vectors)


def ingest(postings: Iterable[Posting], embedder: Embedder, store: VectorStore) -> None:
    """Embed every posting's text and put it into ``store``."""
    store.upsert((posting.id, embedder.embed(posting.text)) for posting in postings)


class Bm25:
    """Okapi BM25 over the words of each document."""

    def __init__(self, documents: Iterable[tuple[str, str]], k1: float = 1.2, b: float = 0.75):
        self._k1 = k1
        self._b = b
        self._terms: dict[str, Counter[str]] = {}
        for document_id, text in documents:
            self._terms[document_id] = Counter(words(text))
        lengths = [sum(terms.values()) for terms in self._terms.values()]
        self._average_length = sum(lengths) / len(lengths) if lengths else 0.0
        frequency: Counter[str] = Counter()
        for terms in self._terms.values():
            frequency.update(terms.keys())
        count = len(self._terms)
        self._idf = {
            term: math.log(1 + (count - n + 0.5) / (n + 0.5)) for term, n in frequency.items()
        }

    def search(self, query: str, k: int) -> list[Hit]:
        query_terms = set(words(query))
        hits: list[Hit] = []
        for document_id, terms in self._terms.items():
            length = sum(terms.values())
            score = 0.0
            for term in query_terms:
                tf = terms.get(term, 0)
                if tf:
                    norm = self._k1 * (1 - self._b + self._b * length / self._average_length)
                    score += self._idf[term] * tf * (self._k1 + 1) / (tf + norm)
            if score > 0:
                hits.append(Hit(document_id, score))
        hits.sort(key=lambda hit: (-hit.score, hit.posting_id))
        return hits[:k]


class Retriever:
    """The postings that best match a question: BM25 and the embedding, combined."""

    def __init__(
        self,
        postings: Iterable[Posting],
        embedder: Embedder,
        store: VectorStore,
        *,
        lexical_weight: float = LEXICAL_WEIGHT,
    ) -> None:
        self._lexical_weight = lexical_weight
        self._postings = {posting.id: posting for posting in postings}
        self._embedder = embedder
        self._store = store
        self._bm25 = Bm25((p.id, p.text) for p in self._postings.values())

    @classmethod
    def over(
        cls,
        postings: Sequence[Posting],
        *,
        embedder: Embedder | None = None,
        store: VectorStore | None = None,
    ) -> "Retriever":
        """A retriever over ``postings``, ingested into ``store``.

        By default with :class:`HashingEmbedder` and an :class:`InMemoryVectorStore`.
        """
        embedder = embedder or HashingEmbedder()
        store = store if store is not None else InMemoryVectorStore(embedder.dimensions)
        ingest(postings, embedder, store)
        return cls(postings, embedder, store)

    def posting(self, posting_id: str) -> Posting | None:
        return self._postings.get(posting_id)

    def retrieve(self, question: str, k: int) -> list[Hit]:
        """The ``k`` best postings for ``question``, best first."""
        lexical = self._bm25.search(question, _CANDIDATES)
        semantic = self._store.nearest(self._embedder.embed(question), _CANDIDATES)
        fused: dict[str, float] = {}
        for ranking, weight in (
            (lexical, self._lexical_weight),
            (semantic, 1 - self._lexical_weight),
        ):
            if not ranking:
                continue
            top = ranking[0].score
            bottom = ranking[-1].score
            spread = top - bottom
            for hit in ranking:
                normalized = 1.0 if spread <= 0 else (hit.score - bottom) / spread
                fused[hit.posting_id] = fused.get(hit.posting_id, 0.0) + weight * normalized
        ranked = sorted(fused.items(), key=lambda item: (-item[1], item[0]))
        return [Hit(posting_id, round(score, 6)) for posting_id, score in ranked[:k]]
