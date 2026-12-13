"""Offline feature-hashing embedder (no network, deterministic). Good for dev/tests; use a real model
in production — similarity thresholds (0.78 / 0.75) in the design doc are calibrated for those."""

from __future__ import annotations

import hashlib
import math
import re

from devtwin.embeddings.base import Embedder

_WORD = re.compile(r"[a-z0-9_]+")
_STOP = frozenset(
    ["a", "an", "the", "is", "are", "was", "were", "be", "been", "do", "does", "did", "of", "to", "in", "on", "at", "for", "and", "or", "but", "it", "its", "this", "that", "what", "when", "where", "who", "how", "which", "can", "could", "would", "should", "will", "i", "you", "we", "they", "he", "she", "me", "my", "our", "your", "any", "some", "please", "with", "from", "by", "as", "so", "if", "then", "than", "there", "here", "about"])


def _stem(tok: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(tok) > len(suf) + 2 and tok.endswith(suf):
            return tok[: -len(suf)]
    return tok


class HashingEmbedder(Embedder):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        toks = [_stem(t) for t in _WORD.findall(text.lower()) if t not in _STOP]
        feats = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            vec[h % self.dims] += 1.0 if (h >> 63) & 1 else -1.0
        n = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / n for v in vec]
