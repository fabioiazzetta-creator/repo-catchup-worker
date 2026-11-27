"""Garde-fou anti-image pour les appels directs à l'API Mistral (chat completions).

Problème : l'API n'accepte les images que en URL https://... ou en base64
image/png|jpeg|gif|webp. Un bloc `data:image/svg+xml;base64,...` (capture SVG,
ex. rendu de slide) provoque : 400 code 3051 "Image content must be a URL
(starting with 'https') or base64 encoded image...". Si l'image reste dans
l'historique, l'erreur persiste à chaque message et "contamine" la session.

Usage : appeler clean_messages() sur la liste des messages à chaque appel API.
Mode strict (recommandé si la session a déjà vu des images) : ne garder que
le texte, toutes images confondues.
"""

from __future__ import annotations

import re
from typing import Any

ALLOWED_IMG_PREFIXES = (
    "data:image/png;base64,",
    "data:image/jpeg;base64,",
    "data:image/gif;base64,",
    "data:image/webp;base64,",
)

_SVG_OR_OTHER = re.compile(r"^data:image/(?!png|jpeg|gif|webp)", re.I)


def _keep_block(block: Any, strict: bool) -> bool:
    if not isinstance(block, dict):
        return True
    if block.get("type") == "text":
        return True
    if strict:
        return False
    if block.get("type") == "image_url":
        url = str((block.get("image_url") or {}).get("url", ""))
        return url.startswith("https://") or url.startswith(ALLOWED_IMG_PREFIXES)
    return False


def clean_messages(messages: list[dict], strict: bool = False) -> list[dict]:
    """Retourne une copie des messages sans bloc image non supporté (SVG, etc.).

    strict=True : supprime TOUTES les images (texte uniquement) — à utiliser si
    la session a déjà ingéré des captures (anti-contamination).
    """
    out: list[dict] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str) or content is None:
            out.append(m)
            continue
        blocks = [b for b in content if _keep_block(b, strict)]
        if blocks or not isinstance(content, list):
            out.append({**m, "content": blocks if isinstance(content, list) else content})
    return out


def assert_no_bad_images(messages: list[dict]) -> None:
    """Lève ValueError si un bloc image non supporté (ex. SVG) est présent."""
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "image_url":
                url = str((b.get("image_url") or {}).get("url", ""))
                if _SVG_OR_OTHER.match(url):
                    raise ValueError(f"bloc image non supporté (SVG ?) détecté: {url[:60]}...")


if __name__ == "__main__":
    demo = [
        {"role": "user", "content": [
            {"type": "text", "text": "voici ma slide"},
            {"type": "image_url", "image_url": {"url": "data:image/svg+xml;base64,PHN2Zz4="}},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
            {"type": "image_url", "image_url": {"url": "https://example.com/slide.png"}},
        ]},
    ]
    cleaned = clean_messages(demo)
    kinds = [b["type"] for b in cleaned[0]["content"]]
    urls = [b.get("image_url", {}).get("url", "")[:30] for b in cleaned[0]["content"] if b["type"] == "image_url"]
    assert kinds == ["text", "image_url", "image_url"], kinds
    assert all("svg" not in u for u in urls), urls
    assert_no_bad_images(cleaned)  # ne lève pas
    try:
        assert_no_bad_images(demo)
    except ValueError:
        pass
    else:
        raise AssertionError("assert_no_bad_images aurait dû lever sur le SVG")
    strict = clean_messages(demo, strict=True)
    assert [b["type"] for b in strict[0]["content"]] == ["text"]
    print("anti-image-guard OK")
