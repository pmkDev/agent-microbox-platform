"""Retrieval at its interface: the corpus goes in, ranked posting ids come out.

The same contract runs against every vector store; the retriever is tested over the
committed corpus with questions whose answer is known from the corpus itself.
"""

import uuid
from collections.abc import Callable, Iterator

import pytest
from amp_corpus import load_postings
from amp_rag_agent.pgvector import PgVectorStore
from amp_rag_agent.retrieval import (
    HashingEmbedder,
    InMemoryVectorStore,
    Retriever,
    VectorStore,
    ingest,
)

MakeStore = Callable[[int], VectorStore]


@pytest.fixture(params=["in-memory", "pgvector"])
def make_store(request: pytest.FixtureRequest) -> Iterator[MakeStore]:
    """Each contract test runs against every vector store, each time on an empty one."""
    if request.param == "in-memory":
        yield InMemoryVectorStore
        return
    dsn: str = request.getfixturevalue("pgvector")
    opened: list[PgVectorStore] = []

    def make(dimensions: int) -> VectorStore:
        store = PgVectorStore.connect(dsn, dimensions, table=f"vectors_{uuid.uuid4().hex}")
        opened.append(store)
        return store

    yield make
    for store in opened:
        store.close()


@pytest.fixture(scope="module")
def retriever() -> Retriever:
    return Retriever.over(load_postings())


def test_the_embedding_is_deterministic_and_unit_length() -> None:
    embedder = HashingEmbedder()
    first = embedder.embed("Senior Backend-Entwickler:in (m/w/d) Python")
    again = HashingEmbedder().embed("Senior Backend-Entwickler:in (m/w/d) Python")

    assert first == again
    assert len(first) == embedder.dimensions
    assert sum(x * x for x in first) == pytest.approx(1.0)


def test_similar_words_embed_closer_than_unrelated_ones() -> None:
    embedder = HashingEmbedder()

    def cosine(a: str, b: str) -> float:
        return sum(x * y for x, y in zip(embedder.embed(a), embedder.embed(b), strict=True))

    # A German compound shares most character n-grams with its parts.
    assert cosine("Softwareentwickler", "Entwickler Software") > cosine(
        "Softwareentwickler", "Pflegefachkraft"
    )


def test_a_vector_store_returns_the_nearest_postings_first(
    make_store: MakeStore,
) -> None:
    store = make_store(3)
    store.upsert([("a", [1.0, 0.0, 0.0]), ("b", [0.0, 1.0, 0.0]), ("c", [0.6, 0.8, 0.0])])

    hits = store.nearest([1.0, 0.0, 0.0], 2)

    assert [hit.posting_id for hit in hits] == ["a", "c"]
    assert hits[0].score == pytest.approx(1.0)
    assert hits[1].score == pytest.approx(0.6)


def test_a_vector_store_replaces_a_posting_upserted_again(
    make_store: MakeStore,
) -> None:
    store = make_store(2)
    store.upsert([("a", [1.0, 0.0]), ("b", [0.0, 1.0])])
    store.upsert([("a", [0.0, 1.0])])

    assert len(store) == 2
    assert {hit.posting_id for hit in store.nearest([0.0, 1.0], 2)} == {"a", "b"}


def test_a_vector_store_refuses_vectors_of_the_wrong_size(
    make_store: MakeStore,
) -> None:
    store = make_store(2)
    with pytest.raises(ValueError, match="dimensions"):
        store.upsert([("a", [1.0, 0.0, 0.0])])


def test_a_vector_store_ranks_by_posting_id_for_a_vector_of_zeros(
    make_store: MakeStore,
) -> None:
    # A question of stop words only embeds to zeros: it is equally far from everything.
    store = make_store(2)
    store.upsert([("b", [1.0, 0.0]), ("c", [0.0, 1.0]), ("a", [0.6, 0.8])])

    hits = store.nearest([0.0, 0.0], 2)

    assert [(hit.posting_id, hit.score) for hit in hits] == [("a", 0.0), ("b", 0.0)]


def test_a_vector_store_returns_k_hits_out_of_many(make_store: MakeStore) -> None:
    # More hits than an approximate index looks at by default (pgvector's HNSW: 40).
    embedder = HashingEmbedder(dimensions=64)
    postings = load_postings()
    store = make_store(embedder.dimensions)
    ingest(postings, embedder, store)

    hits = store.nearest(embedder.embed("Softwareentwickler Python"), 60)

    assert len(hits) == 60
    assert len({hit.posting_id for hit in hits}) == 60
    assert [hit.score for hit in hits] == sorted((hit.score for hit in hits), reverse=True)


def test_ingest_puts_every_posting_into_the_store() -> None:
    postings = load_postings()
    embedder = HashingEmbedder()
    store = InMemoryVectorStore(embedder.dimensions)

    ingest(postings, embedder, store)

    assert len(store) == len(postings) == 200


@pytest.mark.parametrize(
    ("question", "posting_id"),
    [
        # The reference number is unique to one posting.
        ("Which job has the reference 2026-7383?", "en-021"),
        ("Welche Stelle hat die Kennziffer 2026-3245?", "de-021"),
        # Title, company and town together name one posting.
        (
            "Wie viel verdient man als Data Engineer bei Blauwalden Analytics in Haselbrück?",
            "de-021",
        ),
        ("What does the HGV Class 1 Driver job in Port Elsby pay?", "en-013"),
    ],
)
def test_the_retriever_ranks_the_posting_that_answers_first(
    retriever: Retriever, question: str, posting_id: str
) -> None:
    hits = retriever.retrieve(question, k=5)

    assert hits[0].posting_id == posting_id
    assert len(hits) == 5
    assert len({hit.posting_id for hit in hits}) == 5


def test_the_retriever_gives_every_hit_its_posting(retriever: Retriever) -> None:
    hits = retriever.retrieve("Practice Nurse in Eastholm", k=3)

    for hit in hits:
        posting = retriever.posting(hit.posting_id)
        assert posting is not None
        assert posting.id == hit.posting_id
    assert retriever.posting("nope") is None
