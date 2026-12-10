import logging
import chromadb
from chromadb.config import Settings
from config import CHROMA_DB_DIR, COLLECTION_NAME
from embeddings import EmbeddingError, embedding_service

logger = logging.getLogger("placementgpt.rag")


class RAGService:
    def __init__(self):
        # Initialize ChromaDB client using the local persistent directory
        self.client = chromadb.PersistentClient(
            path=str(CHROMA_DB_DIR),
            settings=Settings(anonymized_telemetry=False)
        )
        self.collection = self.client.get_or_create_collection(name=COLLECTION_NAME)
        logger.info("ChromaDB PersistentClient initialized at %s (%d chunks)", CHROMA_DB_DIR, self.collection.count())

    def get_collection_count(self) -> int:
        """Return the number of indexed chunks in ChromaDB."""
        return self.collection.count()

    def add_chunks(self, chunks: list[str], metadatas: list[dict], ids: list[str]):
        """Add or update document chunks with their embeddings in ChromaDB."""
        if not chunks:
            return 0

        embeddings = embedding_service.get_embeddings(chunks)

        self.collection.upsert(
            embeddings=embeddings,
            documents=chunks,
            metadatas=metadatas,
            ids=ids
        )
        return len(chunks)

    def search(self, query: str, n_results: int = 5) -> list[dict]:
        """Search ChromaDB for chunks similar to the query."""
        if not query or not query.strip():
            return []

        total_chunks = self.collection.count()
        if total_chunks == 0:
            return []

        effective_n = min(n_results, total_chunks)

        try:
            query_embedding = embedding_service.get_embedding(query)
            results = self.collection.query(
                query_embeddings=[query_embedding],
                n_results=effective_n,
            )
        except EmbeddingError:
            raise
        except Exception as exc:
            logger.exception("ChromaDB similarity search failed")
            raise RuntimeError(f"Vector search failed: {exc}") from exc

        formatted_results = []
        if results and results.get("documents") and len(results["documents"]) > 0:
            documents = results["documents"][0]
            metadatas = results["metadatas"][0]

            for doc, meta in zip(documents, metadatas):
                formatted_results.append({
                    "content": doc,
                    "metadata": meta,
                })

        return formatted_results


# Singleton instance
rag_service = RAGService()
