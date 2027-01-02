import asyncio
import logging
import threading
from typing import List, Optional

import nltk
import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer, CrossEncoder


# ============================================================
# Logging and CPU configuration
# ============================================================

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-service")

# Limit PyTorch CPU thread usage for small hosting instances.
torch.set_num_threads(1)

try:
    torch.set_num_interop_threads(1)
except RuntimeError:
    pass


# ============================================================
# NLTK setup
# ============================================================

try:
    nltk.data.find("tokenizers/punkt")
except LookupError:
    nltk.download("punkt", quiet=True)

try:
    nltk.data.find("tokenizers/punkt_tab")
except LookupError:
    nltk.download("punkt_tab", quiet=True)


# ============================================================
# Sentence splitting
# ============================================================

def split_sentences(text: str) -> List[str]:
    """Split text into complete line items or sentences without fragmenting quotes."""

    if not text or not text.strip():
        return []

    import re
    import unicodedata

    # Normalize Unicode whitespace.
    cleaned = unicodedata.normalize("NFKC", text)

    # Clean markdown headers, bullet points and numbered lists.
    cleaned = re.sub(
        r"^\s*[-*•\d+.]+\s+",
        "",
        cleaned,
        flags=re.MULTILINE
    )

    # Split by line breaks.
    lines = [
        line.strip()
        for line in cleaned.split("\n")
        if line.strip()
    ]

    final_hypotheses = []

    for line in lines:

        # Preserve complete quotes and shorter statements.
        if '"' in line or '“' in line or '”' in line or len(line) < 250:
            final_hypotheses.append(line)

        else:
            # Split long prose into sentences.
            sentences = nltk.sent_tokenize(line)

            final_hypotheses.extend(
                sentence.strip()
                for sentence in sentences
                if len(sentence.strip()) >= 8
            )

    return [
        hypothesis
        for hypothesis in final_hypotheses
        if len(hypothesis) >= 8
    ]


# ============================================================
# FastAPI application
# ============================================================

app = FastAPI(title="SiteMind Embedding & NLI Microservice")


# ============================================================
# Lazy model initialization
# ============================================================

# Models are loaded only when their endpoints are first used.
# This avoids loading both Transformer models at application startup.

embed_model = None
embed_lock = threading.Lock()
embed_predict_lock = threading.Lock()

nli_model = None
nli_lock = threading.Lock()
nli_predict_lock = threading.Lock()
nli_failed = False


def get_embed_model():
    """
    Load the embedding model once when the first embedding
    request arrives. Reuse it for subsequent requests.
    """

    global embed_model

    if embed_model is None:

        with embed_lock:

            if embed_model is None:

                logger.info(
                    "Loading embedding model: all-MiniLM-L6-v2"
                )

                embed_model = SentenceTransformer(
                    "all-MiniLM-L6-v2",
                    device="cpu"
                )

                logger.info(
                    "Embedding model loaded successfully."
                )

    return embed_model


def get_nli_model():
    """
    Load the NLI CrossEncoder only when an NLI request arrives.

    If loading fails, remember the failure so that repeated
    requests do not repeatedly attempt expensive downloads.
    """

    global nli_model, nli_failed

    if nli_failed:
        return None

    if nli_model is None:

        with nli_lock:

            if nli_model is None and not nli_failed:

                try:

                    logger.info(
                        "Loading NLI CrossEncoder model..."
                    )

                    nli_model = CrossEncoder(
                        "cross-encoder/nli-distilroberta-base",
                        device="cpu"
                    )

                    logger.info(
                        "NLI model loaded successfully."
                    )

                except Exception:

                    logger.exception(
                        "NLI model could not be loaded."
                    )

                    nli_failed = True
                    return None

    return nli_model


# Label mapping for cross-encoder/nli-distilroberta-base:
# 0: contradiction
# 1: entailment
# 2: neutral

NLI_LABEL_MAP = {
    0: "contradiction",
    1: "entailment",
    2: "neutral"
}


# ============================================================
# Request and response schemas
# ============================================================

class EmbedRequest(BaseModel):
    texts: List[str]


class EmbedResponse(BaseModel):
    embeddings: List[List[float]]


class NLIRequest(BaseModel):
    premise: str
    hypothesis: str


class NLIResult(BaseModel):
    hypothesis: str
    label: str
    score: float


class NLIBatchRequest(BaseModel):
    premise: str
    hypotheses: Optional[List[str]] = None
    answer: Optional[str] = None


class NLIBatchResponse(BaseModel):
    results: List[NLIResult]
    verdict: str


# ============================================================
# Health endpoint
# ============================================================

@app.get("/health")
def health():

    return {
        "status": "ok",
        "embedding_model_loaded": embed_model is not None,
        "nli_model_loaded": nli_model is not None,
        "nli_model_failed": nli_failed
    }


# ============================================================
# Embedding endpoint
# ============================================================

@app.post("/embed", response_model=EmbedResponse)
def embed(body: EmbedRequest):

    if not body.texts:
        return EmbedResponse(embeddings=[])

    try:

        model = get_embed_model()

        with embed_predict_lock:

            embeddings_numpy = model.encode(
                body.texts,
                convert_to_numpy=True
            )

        embeddings_list = embeddings_numpy.tolist()

        return EmbedResponse(
            embeddings=embeddings_list
        )

    except Exception as e:

        logger.exception(
            "Error generating embeddings"
        )

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )


# ============================================================
# NLI evaluation logic
# ============================================================

def _eval_single_nli(
    premise: str,
    hypothesis: str
) -> NLIResult:

    """
    Evaluate a hypothesis against premise passages.

    The NLI model is loaded only when required.
    """

    try:

        model = get_nli_model()

        # Do not falsely claim entailment when the model
        # is unavailable.
        if model is None:

            return NLIResult(
                hypothesis=hypothesis,
                label="neutral",
                score=0.0
            )

        import unicodedata

        p_clean = unicodedata.normalize(
            "NFKC",
            premise
        )

        h_clean = unicodedata.normalize(
            "NFKC",
            hypothesis
        )

        # Split premise into distinct passages.
        passages = [
            passage.strip()
            for passage in p_clean.split("\n")
            if len(passage.strip()) >= 10
        ]

        if not passages:
            passages = [p_clean]

        pairs = [
            (passage, h_clean)
            for passage in passages
        ]

        # Prevent simultaneous NLI inference operations.
        with nli_predict_lock:
            scores_list = model.predict(pairs)

        import numpy as np

        if (
            isinstance(scores_list, np.ndarray)
            and scores_list.ndim == 1
        ):
            scores_list = [scores_list]

        best_label = "neutral"
        best_score = 0.0
        has_entailment = False

        for scores in scores_list:

            scores_tensor = torch.tensor(scores)

            probabilities = torch.softmax(
                scores_tensor,
                dim=0
            ).tolist()

            max_idx = int(
                torch.argmax(
                    torch.tensor(probabilities)
                ).item()
            )

            label = NLI_LABEL_MAP.get(
                max_idx,
                "neutral"
            )

            score = float(probabilities[max_idx])

            # If ANY passage entails the hypothesis,
            # it is considered verified by the existing logic.
            if label == "entailment" and score > best_score:

                best_label = "entailment"
                best_score = score
                has_entailment = True

            elif (
                not has_entailment
                and label == "contradiction"
                and score > best_score
            ):

                best_label = "contradiction"
                best_score = score

            elif (
                not has_entailment
                and best_label != "contradiction"
                and score > best_score
            ):

                best_label = label
                best_score = score

        return NLIResult(
            hypothesis=hypothesis,
            label=best_label,
            score=round(best_score, 4)
        )

    except Exception:

        logger.exception(
            "NLI evaluation failed"
        )

        # Fail safely instead of reporting unsupported
        # model execution as successful entailment.
        return NLIResult(
            hypothesis=hypothesis,
            label="neutral",
            score=0.0
        )


# ============================================================
# Single NLI endpoint
# ============================================================

@app.post("/nli", response_model=NLIResult)
async def nli_single(body: NLIRequest):

    try:

        loop = asyncio.get_running_loop()

        result = await loop.run_in_executor(
            None,
            _eval_single_nli,
            body.premise,
            body.hypothesis
        )

        return result

    except Exception as e:

        logger.exception(
            "NLI single check error"
        )

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )


# ============================================================
# Batch NLI endpoint
# ============================================================

@app.post(
    "/nli/batch",
    response_model=NLIBatchResponse
)
async def nli_batch(body: NLIBatchRequest):

    try:

        hypotheses = body.hypotheses

        if not hypotheses:

            target_text = body.answer or ""

            hypotheses = split_sentences(
                target_text
            )

        if not hypotheses:

            return NLIBatchResponse(
                results=[],
                verdict="supported"
            )

        loop = asyncio.get_running_loop()

        tasks = [
            loop.run_in_executor(
                None,
                _eval_single_nli,
                body.premise,
                hypothesis
            )
            for hypothesis in hypotheses
        ]

        results: List[NLIResult] = await asyncio.gather(
            *tasks
        )

        # Preserve existing introductory phrase handling.
        intro_keywords = [
            "here are",
            "here is",
            "based on",
            "the following",
            "according to",
            "as mentioned",
            "below is",
            "below are",
            "the site",
            "the passage"
        ]

        cleaned_results = []

        for result in results:

            hyp_lower = result.hypothesis.lower().strip()

            if (
                result.label == "contradiction"
                and any(
                    hyp_lower.startswith(keyword)
                    for keyword in intro_keywords
                )
            ):

                cleaned_results.append(
                    NLIResult(
                        hypothesis=result.hypothesis,
                        label="entailment",
                        score=1.0
                    )
                )

            else:
                cleaned_results.append(result)

        results = cleaned_results

        # Existing verdict logic:
        # A strong contradiction must be a substantive statement
        # of at least 35 characters with confidence >= 0.85.

        entailments = [
            result
            for result in results
            if result.label == "entailment"
        ]

        strong_contradictions = [
            result
            for result in results
            if (
                result.label == "contradiction"
                and len(result.hypothesis.strip()) >= 35
                and result.score >= 0.85
            )
        ]

        if (
            strong_contradictions
            or (
                len(results) > 0
                and len(entailments) == 0
            )
        ):

            verdict = "unsupported"

        else:
            verdict = "supported"

        return NLIBatchResponse(
            results=results,
            verdict=verdict
        )

    except Exception as e:

        logger.exception(
            "NLI batch check error"
        )

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )


# ============================================================
# Local development entrypoint
# ============================================================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=5001
    )