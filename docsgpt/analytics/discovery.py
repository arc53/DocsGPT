"""Topic discovery's numpy side: group question vectors, carry group ids across runs, put new questions in groups.

Everything works on cosine similarity of unit vectors, so a similarity is a dot product, taken after the model's
common direction is removed. Embedding models are anisotropic: every granite vector leans the same way, so two
unrelated questions score about 0.76 and two about the same thing about 0.84, too close for any threshold.
Subtracting a reference mean (:func:`reference_mean`: the mean vector of ``REFERENCE_QUESTIONS``, varied questions in
several languages about nothing in particular) spreads them to about 0.03 and 0.38. The reference is fixed, not the
agent's own mean, so a topic that dominates an agent's traffic does not cancel itself out, and centres from one
week compare with the next.

:func:`group` is the
"community" grouping sentence-transformers uses for fast clustering, written on numpy so it needs no new
dependency: every question within ``similarity`` of a seed question joins it, seeds with the most neighbours go
first, and a question joins one group only. A pass then puts every question with the group whose centre is closest
(above the same threshold), which evens out where two groups met, and drops a group that ends with too few
conversations. Questions in no group are noise: they wait for the next run, where they may form a group of their
own.

:func:`match` keeps a group's id from one run to the next, as BERTopic's ``merge_models`` keeps a topic: a new group
takes the id of the most similar old group above a threshold, each old id at most once, the closest pairs first.
"""

from __future__ import annotations

from typing import Callable, Mapping, Optional, Sequence

import numpy as np

#: Refinement passes after the seed grouping; one is nearly always enough, the second settles the rest.
REFINE_PASSES = 2

#: Varied questions about nothing in particular, in several languages: their mean vector is the model's common
#: direction, removed before any similarity is taken. Changing this list moves every centre a little; a stored
#: group still keeps its id while it stays above the match threshold.
REFERENCE_QUESTIONS = (
    "How do I reset my password?", "What time does the store open on Sunday?",
    "Explain the difference between TCP and UDP.", "My order arrived damaged, what should I do?",
    "Can you recommend a good book about history?", "How do I export a report to PDF?",
    "What are the side effects of ibuprofen?", "Where can I find the API documentation?",
    "How do I connect my printer to wifi?", "Is there a student discount?", "Why is my app crashing on startup?",
    "How do I invite a colleague to my workspace?", "What programming languages do you support?",
    "How long does shipping to Canada take?", "Can I use this offline?", "How do I delete my account?",
    "What does this error message mean?", "Comment changer la langue de l'interface ?",
    "¿Dónde está la configuración de notificaciones?", "Wie installiere ich das Update?",
    "Как добавить нового пользователя?", "如何导出数据？", "データをバックアップする方法は？",
    "What is the capital of Australia?", "Write a short summary of this article.", "How do I integrate with Slack?",
    "What are your opening hours?", "How secure is my data?", "Can I schedule a meeting for tomorrow?",
    "How do I change the font size?", "What is machine learning?", "Help, nothing works", "thanks!",
    "How much does the premium plan cost?", "How do I train a custom model?", "What file formats can I upload?",
    "Is there a mobile app?", "How do I report a bug?", "Can I customize the theme colors?",
    "What happens when my trial ends?",
)


def reference_mean(embed: Callable[[list[str]], list[list[float]]]) -> np.ndarray:
    """The mean vector of ``REFERENCE_QUESTIONS`` under ``embed``.

    Args:
        embed: The model's ``embed_documents``.

    Returns:
        A ``(d,)`` vector, not normalised.
    """
    return np.asarray(embed(list(REFERENCE_QUESTIONS)), dtype=np.float32).mean(axis=0)


def centre(vectors: np.ndarray, mean: np.ndarray) -> np.ndarray:
    """``vectors`` with the reference ``mean`` removed, scaled to unit length: what every similarity reads.

    Args:
        vectors: ``(n, d)`` raw embeddings.
        mean: :func:`reference_mean` of the same model.

    Returns:
        ``(n, d)`` unit vectors.
    """
    return normalise(np.asarray(vectors, dtype=np.float32) - np.asarray(mean, dtype=np.float32))


def normalise(vectors: np.ndarray) -> np.ndarray:
    """Rows scaled to unit length (a zero row stays zero), as float32.

    Args:
        vectors: ``(n, d)`` vectors.

    Returns:
        ``(n, d)`` unit vectors.
    """
    vectors = np.asarray(vectors, dtype=np.float32)
    if vectors.ndim != 2:
        vectors = vectors.reshape(len(vectors), -1)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return np.divide(vectors, norms, out=np.zeros_like(vectors), where=norms > 0)


def centroid(vectors: np.ndarray) -> np.ndarray:
    """The unit-length mean direction of ``vectors``.

    Args:
        vectors: ``(n, d)`` vectors, ``n >= 1``.

    Returns:
        A ``(d,)`` unit vector.
    """
    mean = normalise(vectors).mean(axis=0)
    norm = float(np.linalg.norm(mean))
    return mean / norm if norm > 0 else mean


def _conversations(members: np.ndarray, conversations: Sequence[str]) -> int:
    return len({conversations[i] for i in members.tolist()})


def group(vectors: np.ndarray, conversations: Sequence[str], similarity: float,
          min_conversations: int, assign_similarity: Optional[float] = None) -> list[np.ndarray]:
    """Group similar questions; see the module docstring.

    Args:
        vectors: ``(n, d)`` question vectors.
        conversations: Per question, its conversation id; a group counts distinct conversations, so one person
            asking the same thing ten times is not a topic.
        similarity: Least cosine similarity to a group's seed.
        min_conversations: Fewest distinct conversations a group needs to be kept.
        assign_similarity: Least similarity to a group's centre when refining; ``similarity`` when omitted. A
            question is closer to a centre than to most single questions, so this can be the higher of the two.

    Returns:
        The groups, each an ascending array of row indices, largest first (ties by first index).
    """
    n = len(vectors)
    if n == 0:
        return []
    unit = normalise(vectors)
    neighbours = (unit @ unit.T) >= similarity
    counts = neighbours.sum(axis=1)
    taken = np.zeros(n, dtype=bool)
    seeds: list[np.ndarray] = []
    for i in np.argsort(-counts, kind="stable"):
        if counts[i] < min_conversations:
            break  # sorted: no later seed has enough neighbours either
        if taken[i]:
            continue
        members = np.flatnonzero(neighbours[i] & ~taken)
        if _conversations(members, conversations) < min_conversations:
            continue
        seeds.append(members)
        taken[members] = True
    groups = seeds
    for _ in range(REFINE_PASSES):
        if not groups:
            break
        centres = np.vstack([centroid(unit[g]) for g in groups])
        index, _ = assign(unit, centres, similarity if assign_similarity is None else assign_similarity)
        groups = [np.flatnonzero(index == k) for k in range(len(centres))]
        groups = [g for g in groups if len(g) and _conversations(g, conversations) >= min_conversations]
    return sorted(groups, key=lambda g: (-len(g), int(g[0])))


def assign(vectors: np.ndarray, centres: np.ndarray, threshold: float) -> tuple[np.ndarray, np.ndarray]:
    """The closest centre of each vector, when it is at least ``threshold`` similar.

    Args:
        vectors: ``(n, d)`` vectors.
        centres: ``(k, d)`` unit centres; ``k`` may be 0.
        threshold: Least cosine similarity to join a centre.

    Returns:
        ``(index, similarity)``: per vector the centre's row (``-1`` for none) and its similarity to it (``0.0``
        when there is none).
    """
    n = len(vectors)
    if n == 0 or len(centres) == 0:
        return np.full(n, -1, dtype=int), np.zeros(n, dtype=np.float32)
    sims = normalise(vectors) @ normalise(centres).T
    index = np.argmax(sims, axis=1)
    best = sims[np.arange(n), index]
    index = np.where(best >= threshold, index, -1)
    return index, np.where(index >= 0, best, 0.0).astype(np.float32)


def match(new: np.ndarray, old: Mapping[str, np.ndarray], threshold: float) -> list[Optional[str]]:
    """Which old group id each new group keeps; see the module docstring.

    Args:
        new: ``(k, d)`` centres of this run's groups.
        old: The stored groups' centres by id.
        threshold: Least cosine similarity for a new group to keep an old id.

    Returns:
        Per new group, the old id it keeps, or ``None`` for a new topic.
    """
    out: list[Optional[str]] = [None] * len(new)
    if not len(new) or not old:
        return out
    ids = list(old)
    sims = normalise(new) @ normalise(np.vstack([old[i] for i in ids])).T
    used_new, used_old = set(), set()
    for flat in np.argsort(-sims, axis=None, kind="stable"):
        r, c = np.unravel_index(flat, sims.shape)
        if sims[r, c] < threshold:
            break
        if r in used_new or c in used_old:
            continue
        out[int(r)] = ids[int(c)]
        used_new.add(r)
        used_old.add(c)
    return out
