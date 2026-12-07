"""Appel direct à l'API Mistral (chat completions) — plan 18, étape 2.

stdlib uniquement (urllib) : httpx n'est pas installé dans le venv.
La clé est lue dans l'environnement (MISTRAL_API_KEY) et n'est jamais loguée.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import urllib.error

API_URL = "https://api.mistral.ai/v1/chat/completions"
TIMEOUT_S = 90          # lectus API sain : 1-2 s au 1er token, puis 110-130 tok/s (audit 18)
RETRIES = 2             # retry de l'appel seul (pas de retry côté Vibe pour ces routines)
# Effort de raisonnement passé à l'API. Défaut LOW pour les routines directes : l'objectif
# de cette itération est la latence (< 30 s) ; medium/high alourdissent surtout le bloc
# "thinking" (mesuré : > 13 k tokens de raisonnement sur un CR de COPIL en medium).
# Surcharger avec CDP_REASONING=medium|high si besoin de qualité maximale.
# Valeurs supportées par mistral-large-4-0 : low | medium | high.
REASONING = os.environ.get("CDP_REASONING", "low")


class ApiMistralError(RuntimeError):
    pass


def appel_chat(modele: str, messages: list[dict], *,
               response_format: dict | None = None,
               max_tokens: int | None = None,
               temperature: float = 0.2,
               reasoning: str | None = None) -> dict:
    """POST /v1/chat/completions. Retourne le dict JSON complet (choices[0].message...).

    reasoning : low|medium|high|none selon le modèle (défaut : REASONING, env CDP_REASONING).
    """
    cle = os.environ.get("MISTRAL_API_KEY", "").strip()
    if not cle:
        raise ApiMistralError("MISTRAL_API_KEY absente de l'environnement")
    payload: dict = {
        "model": modele,
        "messages": messages,
        "temperature": temperature,
        "reasoning_effort": reasoning or REASONING,
    }
    if response_format is not None:
        payload["response_format"] = response_format
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    dernier: Exception | None = None
    for tentative in range(1, RETRIES + 2):
        req = urllib.request.Request(
            API_URL, data=data,
            headers={"Authorization": f"Bearer {cle}", "Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                brut = resp.read().decode("utf-8")
            body = json.loads(brut)
            body["_duree_s"] = round(time.monotonic() - t0, 1)
            body["_tentative"] = tentative
            return body
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            dernier = ApiMistralError(f"HTTP {e.code} après {time.monotonic()-t0:.1f}s : {detail}")
            # 4xx (sauf 429) : inutile de retenter
            if 400 <= e.code < 500 and e.code != 429:
                break
        except Exception as e:
            dernier = ApiMistralError(f"{type(e).__name__} après {time.monotonic()-t0:.1f}s : {e}")
        if tentative <= RETRIES:
            time.sleep(2 * tentative)
    raise dernier or ApiMistralError("échec appel API")


def texte_reponse(body: dict) -> str:
    """Texte du choix 0 (content peut être une str ou une liste de blocs)."""
    msg = body["choices"][0]["message"]
    c = msg.get("content") or ""
    if isinstance(c, list):
        return "".join(part.get("text", "") for part in c if isinstance(part, dict))
    return c


def json_reponse(body: dict) -> dict:
    """Parse le content JSON (response_format json_schema garantit du JSON)."""
    return json.loads(texte_reponse(body))


def appel_json(modele: str, messages: list[dict], schema: dict, *,
               max_tokens: int, temperature: float = 0.2, reasoning: str | None = None,
               log=print) -> tuple[dict, dict]:
    """Appel avec response_format json_schema + retry à budget x3 si la réponse est tronquée
    (le raisonnement consomme une partie du budget max_tokens). Retourne (json parsé, usage cumulé)."""
    body = appel_chat(modele, messages, response_format=schema,
                      max_tokens=max_tokens, temperature=temperature, reasoning=reasoning)
    usage_tot = usage(body)
    try:
        return json_reponse(body), usage_tot
    except json.JSONDecodeError:
        log(f"[api] réponse JSON tronquée (max_tokens={max_tokens}), nouvel appel avec budget x3...")
        body = appel_chat(modele, messages, response_format=schema,
                          max_tokens=max_tokens * 3, temperature=temperature, reasoning=reasoning)
        u = usage(body)
        usage_tot = {k: (usage_tot.get(k) or 0) + (u.get(k) or 0) for k in ("prompt", "completion", "total")}
        return json_reponse(body), usage_tot


def usage(body: dict) -> dict:
    u = body.get("usage") or {}
    return {"prompt": u.get("prompt_tokens"), "completion": u.get("completion_tokens"),
            "total": u.get("total_tokens")}
