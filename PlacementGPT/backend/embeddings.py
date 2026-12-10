import logging
from sentence_transformers import SentenceTransformer
from config import EMBEDDING_MODEL_NAME

logger = logging.getLogger("placementgpt.embeddings")


class EmbeddingError(Exception):
    """Raised when embedding initialization or generation fails."""
    pass


class EmbeddingService:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(EmbeddingService, cls).__new__(cls)
            try:
                # Prefer local cache first to avoid slow Hub retries on startup
                cls._instance.model = SentenceTransformer(
                    EMBEDDING_MODEL_NAME,
                    local_files_only=True,
                )
                logger.info("Loaded embedding model '%s' from local cache", EMBEDDING_MODEL_NAME)
            except Exception:
                try:
                    cls._instance.model = SentenceTransformer(EMBEDDING_MODEL_NAME)
                    logger.info("Loaded embedding model '%s' from HuggingFace Hub", EMBEDDING_MODEL_NAME)
                except Exception as exc:
                    logger.exception("Failed to initialize embedding model '%s'", EMBEDDING_MODEL_NAME)
                    raise EmbeddingError(f"Failed to load embedding model '{EMBEDDING_MODEL_NAME}': {exc}") from exc
        return cls._instance

    def get_embedding(self, text: str) -> list[float]:
        """Generate embedding for a given text."""
        if not text or not text.strip():
            raise EmbeddingError("Cannot generate embedding for empty text")
        try:
            return self.model.encode(text).tolist()
        except Exception as exc:
            logger.exception("Embedding generation failed")
            raise EmbeddingError(f"Embedding generation failed: {exc}") from exc

    def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        """Generate embeddings for a list of texts."""
        if not texts:
            return []
        try:
            return self.model.encode(texts).tolist()
        except Exception as exc:
            logger.exception("Batch embedding generation failed")
            raise EmbeddingError(f"Batch embedding generation failed: {exc}") from exc


# Singleton instance for easy import
embedding_service = EmbeddingService()
