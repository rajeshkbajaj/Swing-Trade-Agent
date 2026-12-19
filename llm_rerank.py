"""
LLM re-ranking layer (cloud or local).

Pipeline:
  1. Run the deterministic rule scorer (`main.run`) → top-N candidates.
  2. For each candidate, build a compact JSON feature card
     (indicators, reasons, fundamentals, recent price action).
  3. Ask an LLM to score each card 0-100 on swing-trade conviction and
     emit a verdict (TRADE / WATCH / SKIP) + 1-line thesis + 1-line risk.
  4. Blend: final = ALPHA * rule_score + (1-ALPHA) * llm_score, re-rank.
  5. Pretty-print and save `output/llm_ranked_<ts>.json`.

Why this is safe:
  - The LLM never invents numbers. It only sees what the scorer produced.
  - Rule score is the floor; LLM can only re-weight, capped by ALPHA.
  - If the LLM call fails, we fall back to the rule ranking.

Providers
---------
Cloud (OpenAI):
    setx OPENAI_API_KEY "sk-..."
    python llm_rerank.py                    # uses gpt-4o-mini by default

Local (Ollama, FREE):
    # 1) install Ollama from https://ollama.com
    # 2) ollama pull llama3.1            (or qwen2.5, mistral, etc.)
    # 3) ollama serve                    (usually auto-started)
    $env:LLM_PROVIDER="ollama"
    $env:LLM_MODEL="llama3.1"
    python llm_rerank.py

CLI flags override env vars. See `python llm_rerank.py -h`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import ssl
import ssl_patch  # noqa: F401  -- corp-proxy TLS fix
import urllib.request
import urllib.error

from rich.console import Console
from rich.table import Table

import data_cache
from main import run as run_pipeline
from swing_scorer import StockScore

console = Console()
OUTPUT_DIR = Path(__file__).parent / "output"

DEFAULT_ALPHA = 0.6           # weight of the deterministic rule score
# NOTE: The LLM layer is entirely OPT-IN. The Streamlit sidebar checkbox
# "Enable LLM re-rank" defaults to False, and nothing here is called unless
# the user explicitly clicks "Run LLM re-rank". This default only picks the
# backend if/when the user enables it. Gemini Flash is the default because
# it has a free personal tier (Google AI Studio) and requires the user to
# paste their OWN key -- no shared/office credential is ever used.
DEFAULT_PROVIDER = "gemini"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OLLAMA_MODEL = "llama3.1"
DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# GitHub Models: free, OpenAI-compatible, auth via GitHub Personal Access Token
# (any GitHub account, no billing). Rate-limited per model. Docs:
#   https://docs.github.com/en/github-models
DEFAULT_GITHUB_MODEL = "gpt-4o-mini"
DEFAULT_GITHUB_BASE_URL = "https://models.inference.ai.azure.com"
# Google Gemini via AI Studio (personal, free tier). Bring your own key from
# https://aistudio.google.com/apikey -- do NOT use a corporate/office key.
DEFAULT_GEMINI_MODEL = "gemini-2.0-flash"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

SYSTEM_PROMPT = """You are a disciplined swing-trade analyst for Indian (NSE) equities.
You will receive a JSON array of pre-screened candidates. Each candidate already
passed a deterministic technical+fundamental filter. For EVERY candidate output a
single JSON object with these EXACT keys:

  symbol           - copy from input
  llm_score        - integer 0..100 (your conviction for a 5-15 day long swing)
  verdict          - one of "TRADE", "WATCH", "SKIP"
  thesis           - ONE short sentence on the strongest reason
  risk             - ONE short sentence on the biggest risk / what would invalidate

Hard rules:
  * Use ONLY the numbers provided. Do NOT invent prices, ratios, or news.
  * Be skeptical: extended runs, weak R:R (< 1.5), thin liquidity, or
    elevated PE with no growth should drop llm_score.
  * Strong, clean uptrend stacks (price > EMA20 > EMA50), RSI 55-65, ADX > 25,
    volume confirmation, healthy fundamentals (ROE > 12, D/E < 1) should raise it.
  * Return STRICT JSON: a top-level object {"picks": [ ... ]}. No prose, no
    markdown fences. The "picks" array length MUST equal the input length and
    preserve the original symbols.
"""


# ----------------------------- Feature engineering -----------------------------

def _recent_action(symbol: str, lookback: int = 10) -> dict[str, Any]:
    """Compact summary of the last `lookback` daily bars from the cache."""
    df = data_cache.load(symbol)
    if df is None or df.empty or "Close" not in df.columns:
        return {}
    tail = df.tail(lookback).copy()
    try:
        closes = tail["Close"].astype(float).round(2).tolist()
        vols = tail["Volume"].astype(float).round(0).tolist() if "Volume" in tail else []
        first, last = float(tail["Close"].iloc[0]), float(tail["Close"].iloc[-1])
        pct = round((last / first - 1.0) * 100.0, 2) if first else 0.0
        hi52 = float(df["High"].tail(252).max()) if "High" in df else None
        lo52 = float(df["Low"].tail(252).min()) if "Low" in df else None
        return {
            "closes_last_n": closes,
            "volumes_last_n": vols[-5:],   # keep payload small
            "pct_change_last_n": pct,
            "dist_from_52w_high_pct": round((last / hi52 - 1.0) * 100.0, 2) if hi52 else None,
            "dist_from_52w_low_pct":  round((last / lo52 - 1.0) * 100.0, 2) if lo52 else None,
        }
    except Exception:
        return {}


def _feature_card(s: StockScore) -> dict[str, Any]:
    """Build the JSON card that's shown to the LLM."""
    card = s.to_dict()
    card["recent_action"] = _recent_action(s.symbol)
    return card


# ----------------------------- LLM call (OpenAI) -------------------------------

def _call_openai_compatible(
    payload: list[dict],
    model: str,
    api_key: str,
    base_url: str | None = None,
    env_key_name: str = "OPENAI_API_KEY",
    provider_label: str = "OpenAI-compatible",
    use_json_object: bool = True,
) -> dict[str, Any]:
    """Generic call for any OpenAI-compatible endpoint (OpenAI, Groq, OpenRouter)."""
    from openai import OpenAI

    api_key = api_key or os.getenv(env_key_name)
    if not api_key:
        raise RuntimeError(
            f"{env_key_name} is not set. Paste a key in the sidebar, "
            f"set the env var, or switch to a different provider."
        )

    # The OpenAI SDK uses httpx, which does NOT honour the ssl_patch shim
    # used elsewhere in the project (that one patches `requests` / `curl_cffi`).
    # On a corporate TLS-intercepting proxy this manifests as a generic
    # "Connection error". Build an httpx client that:
    #   - disables verify (matches the rest of the app's posture)
    #   - honours HTTPS_PROXY / HTTP_PROXY env vars (httpx does this by default
    #     if `trust_env=True`, which is the default).
    http_client = None
    try:
        import httpx  # type: ignore
        http_client = httpx.Client(verify=False, timeout=60.0, trust_env=True)
    except Exception:
        http_client = None

    client_kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url:
        client_kwargs["base_url"] = base_url
    if http_client is not None:
        client_kwargs["http_client"] = http_client

    try:
        client = OpenAI(**client_kwargs)
    except TypeError:
        # Very old openai SDK -- fall back without custom http_client.
        client_kwargs.pop("http_client", None)
        client = OpenAI(**client_kwargs)

    user_msg = (
        "Re-rank these candidates. Return strict JSON only.\n\n"
        f"```json\n{json.dumps(payload, indent=2)}\n```"
    )
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.2,
    }
    if use_json_object:
        kwargs["response_format"] = {"type": "json_object"}

    try:
        resp = client.chat.completions.create(**kwargs)
    except Exception as e:
        # Surface a more actionable message than the SDK's generic
        # "Connection error".
        msg = str(e) or e.__class__.__name__
        hints = []
        if "Connection error" in msg or "ConnectError" in msg or "ConnectTimeout" in msg:
            hints.append(
                "Network can't reach the API endpoint. If you're behind a "
                "corporate proxy set HTTPS_PROXY=http://user:pass@proxy:port "
                "in the shell that launched Streamlit and restart it."
            )
        if "CERTIFICATE" in msg.upper() or "SSL" in msg.upper():
            hints.append(
                "TLS verification failed. SSL verify is already disabled; the "
                "proxy may still be blocking the host. Try Groq "
                "(api.groq.com) which is often allow-listed."
            )
        if "401" in msg or "Unauthorized" in msg or "Incorrect API key" in msg:
            hints.append("API key looks wrong. Re-copy it without spaces.")
        suffix = (" — " + " ".join(hints)) if hints else ""
        raise RuntimeError(f"{provider_label} request failed: {msg}{suffix}") from e

    content = resp.choices[0].message.content or "{}"
    content = content.strip()
    if content.startswith("```"):
        content = content.strip("`")
        if content.lower().startswith("json"):
            content = content[4:].lstrip()
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"{provider_label} returned non-JSON content (first 200 chars): "
            f"{content[:200]!r}"
        ) from e


def _call_openai(payload: list[dict], model: str, api_key: str | None = None) -> dict[str, Any]:
    return _call_openai_compatible(
        payload, model, api_key or "",
        base_url=None,
        env_key_name="OPENAI_API_KEY",
        provider_label="OpenAI",
        use_json_object=True,
    )


def _call_groq(payload: list[dict], model: str, api_key: str | None = None) -> dict[str, Any]:
    return _call_openai_compatible(
        payload, model, api_key or "",
        base_url=DEFAULT_GROQ_BASE_URL,
        env_key_name="GROQ_API_KEY",
        provider_label="Groq",
        use_json_object=True,
    )


def _call_openrouter(payload: list[dict], model: str, api_key: str | None = None) -> dict[str, Any]:
    # OpenRouter doesn't always support response_format; ask for JSON in prompt.
    return _call_openai_compatible(
        payload, model, api_key or "",
        base_url=DEFAULT_OPENROUTER_BASE_URL,
        env_key_name="OPENROUTER_API_KEY",
        provider_label="OpenRouter",
        use_json_object=False,
    )


def _call_github(payload: list[dict], model: str, api_key: str | None = None) -> dict[str, Any]:
    """
    GitHub Models -- free OpenAI-compatible inference via GitHub PAT.

    Setup: create a PAT at https://github.com/settings/tokens (no scopes needed
    for public models), paste it into the sidebar as your key, or set
    GITHUB_TOKEN in the environment. Then pick provider = "github".
    Models available include: gpt-4o-mini, gpt-4o, Meta-Llama-3.1-70B-Instruct,
    Mistral-large, Phi-3.5-mini-instruct, etc. See docs for the full list.
    """
    return _call_openai_compatible(
        payload, model, api_key or "",
        base_url=DEFAULT_GITHUB_BASE_URL,
        env_key_name="GITHUB_TOKEN",
        provider_label="GitHub Models",
        # GitHub's inference gateway supports response_format for OpenAI models;
        # for Llama/Mistral etc. it will ignore it and the JSON parse fallback
        # in `_call_openai_compatible` covers markdown fences.
        use_json_object=True,
    )


# ----------------------------- LLM call (Gemini) -------------------------------

def _call_gemini(
    payload: list[dict],
    model: str,
    api_key: str | None = None,
    base_url: str = DEFAULT_GEMINI_BASE_URL,
) -> dict[str, Any]:
    """
    Call Google Gemini via the AI Studio REST endpoint.

    Uses only urllib so no new SDK dependency is required. Bring-your-own
    personal key from https://aistudio.google.com/apikey (free tier).
    Set env var GEMINI_API_KEY, or paste the key in the Streamlit sidebar.
    """
    api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Get a free personal key at "
            "https://aistudio.google.com/apikey, paste it in the sidebar, "
            "or export GEMINI_API_KEY."
        )

    user_msg = (
        "Re-rank these candidates. Return strict JSON only.\n\n"
        f"```json\n{json.dumps(payload, indent=2)}\n```"
    )
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {"role": "user", "parts": [{"text": user_msg}]},
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    url = f"{base_url.rstrip('/')}/models/{model}:generateContent?key={api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Match the rest of the app: tolerate corp-proxy TLS interception.
    ctx = ssl._create_unverified_context() if hasattr(ssl, "_create_unverified_context") else None
    try:
        with urllib.request.urlopen(req, timeout=120, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(
            f"Gemini request failed: HTTP {e.code} {e.reason}. {detail}"
        ) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Gemini network error: {e}") from e

    data = json.loads(raw)
    try:
        content = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(
            f"Gemini returned unexpected shape: {json.dumps(data)[:400]}"
        ) from e
    content = content.strip()
    if content.startswith("```"):
        content = content.strip("`")
        if content.lower().startswith("json"):
            content = content[4:].lstrip()
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"Gemini returned non-JSON content (first 200 chars): {content[:200]!r}"
        ) from e


# ----------------------------- LLM call (Ollama) -------------------------------

def _probe_ollama(host: str, model: str) -> tuple[bool, str]:
    """Return (ok, message) after checking /api/tags for server reachability/model presence."""
    tags_url = host.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(tags_url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return False, (
            f"Ollama server is not reachable at {host}. "
            f"Start it with `ollama serve` (or check the host/port). Detail: {e}"
        )
    except Exception as e:
        return False, f"Ollama responded but /api/tags could not be read: {e}"

    models = []
    for item in (data.get("models") or []):
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            if name:
                models.append(name)
    if not models:
        return False, (
            "Ollama server is reachable, but no models are installed. "
            "Run `ollama pull <model>` first."
        )

    requested = (model or "").strip().lower()
    if requested:
        def _matches(tag: str) -> bool:
            tag = tag.lower()
            return tag == requested or tag.startswith(requested + ":") or requested.startswith(tag + ":")

        if not any(_matches(m) for m in models):
            sample = ", ".join(models[:5])
            return False, (
                f"Ollama server is running, but model '{model}' is not pulled. "
                f"Available models: {sample}. Run `ollama pull {model}`."
            )

    return True, f"Ollama server reachable and model '{model}' is available."

def _call_ollama(payload: list[dict], model: str, host: str, api_key: str | None = None) -> dict[str, Any]:
    url = host.rstrip("/") + "/api/chat"
    ok, probe_msg = _probe_ollama(host, model)
    if not ok:
        raise RuntimeError(probe_msg)
    body = {
        "model": model,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Re-rank these candidates. Return strict JSON only.\n\n"
                    + json.dumps(payload)
                ),
            },
        ],
    }
    headers = {"Content-Type": "application/json"}
    token = api_key or os.getenv("OLLAMA_API_KEY") or os.getenv("OLLAMA_API_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"Ollama call failed at {url}: {e}. "
            f"Preflight check said: {probe_msg}"
        ) from e
    data = json.loads(raw)
    content = (data.get("message") or {}).get("content") or "{}"
    return json.loads(content)


# ----------------------------- Orchestration -----------------------------------

@dataclass
class Ranked:
    symbol: str
    rule_score: int
    llm_score: int
    final_score: float
    verdict: str
    thesis: str
    risk: str
    price: float
    stop_loss: float
    target: float
    risk_reward: float
    confidence: str
    qty: int


def rerank(
    top: list[StockScore],
    provider: str = DEFAULT_PROVIDER,
    model: str | None = None,
    alpha: float = DEFAULT_ALPHA,
    ollama_host: str = DEFAULT_OLLAMA_HOST,
    api_key: str | None = None,
) -> list[Ranked]:
    if not top:
        return []

    cards = [_feature_card(s) for s in top]

    provider = provider.lower()
    if provider == "openai":
        model = model or os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
        result = _call_openai(cards, model, api_key=api_key)
    elif provider == "groq":
        model = model or os.getenv("LLM_MODEL", DEFAULT_GROQ_MODEL)
        result = _call_groq(cards, model, api_key=api_key)
    elif provider == "openrouter":
        model = model or os.getenv("LLM_MODEL", DEFAULT_OPENROUTER_MODEL)
        result = _call_openrouter(cards, model, api_key=api_key)
    elif provider == "github":
        model = model or os.getenv("LLM_MODEL", DEFAULT_GITHUB_MODEL)
        result = _call_github(cards, model, api_key=api_key)
    elif provider == "gemini":
        model = model or os.getenv("LLM_MODEL", DEFAULT_GEMINI_MODEL)
        result = _call_gemini(cards, model, api_key=api_key)
    elif provider == "ollama":
        model = model or os.getenv("LLM_MODEL", DEFAULT_OLLAMA_MODEL)
        result = _call_ollama(cards, model, ollama_host, api_key=api_key)
    else:
        raise ValueError(f"Unknown provider: {provider}")

    picks = result.get("picks") or result.get("results") or []
    by_symbol = {p.get("symbol"): p for p in picks if isinstance(p, dict)}

    ranked: list[Ranked] = []
    for s in top:
        p = by_symbol.get(s.symbol, {})
        try:
            llm_score = int(round(float(p.get("llm_score", s.score))))
        except (TypeError, ValueError):
            llm_score = s.score
        llm_score = max(0, min(100, llm_score))
        final = alpha * s.score + (1.0 - alpha) * llm_score
        ranked.append(
            Ranked(
                symbol=s.symbol,
                rule_score=s.score,
                llm_score=llm_score,
                final_score=round(final, 2),
                verdict=str(p.get("verdict") or "WATCH").upper(),
                thesis=str(p.get("thesis") or "")[:240],
                risk=str(p.get("risk") or "")[:240],
                price=s.price,
                stop_loss=s.stop_loss,
                target=s.target,
                risk_reward=s.risk_reward,
                confidence=s.confidence,
                qty=s.qty,
            )
        )

    ranked.sort(key=lambda r: r.final_score, reverse=True)
    return ranked


# ----------------------------- Output ------------------------------------------

def _render(ranked: list[Ranked]) -> None:
    table = Table(show_lines=True, title="LLM-Re-Ranked Swing Candidates")
    table.add_column("#", style="dim", width=3)
    table.add_column("Symbol", style="bold cyan")
    table.add_column("Final", justify="right", style="bold magenta")
    table.add_column("Rule", justify="right")
    table.add_column("LLM", justify="right")
    table.add_column("Verdict", justify="center")
    table.add_column("Price", justify="right")
    table.add_column("SL", justify="right", style="red")
    table.add_column("TGT", justify="right", style="green")
    table.add_column("R:R", justify="right")
    table.add_column("Thesis / Risk", overflow="fold")

    for i, r in enumerate(ranked, 1):
        verdict_style = {
            "TRADE": "bold green", "WATCH": "yellow", "SKIP": "red",
        }.get(r.verdict, "white")
        table.add_row(
            str(i), r.symbol,
            f"{r.final_score:.1f}", f"{r.rule_score}", f"{r.llm_score}",
            f"[{verdict_style}]{r.verdict}[/]",
            f"{r.price:.2f}", f"{r.stop_loss:.2f}", f"{r.target:.2f}",
            f"1:{r.risk_reward}",
            f"[bold]+[/] {r.thesis}\n[red]-[/] {r.risk}",
        )
    console.print(table)


def _save(ranked: list[Ranked], meta: dict) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = OUTPUT_DIR / f"llm_ranked_{stamp}.json"
    payload = {
        "generated_at": stamp,
        "meta": meta,
        "picks": [asdict(r) for r in ranked],
    }
    path.write_text(json.dumps(payload, indent=2))
    console.print(f"\n[dim]Saved -> {path}")
    return path


# ----------------------------- CLI ---------------------------------------------

def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="LLM re-rank swing-trade candidates.")
    p.add_argument("--provider", default=os.getenv("LLM_PROVIDER", DEFAULT_PROVIDER),
                   choices=["openai", "groq", "openrouter", "github", "gemini", "ollama"],
                   help="LLM backend (default: gemini; or set LLM_PROVIDER).")
    p.add_argument("--model", default=None,
                   help="Model name (default: gemini-2.0-flash for gemini, "
                        "gpt-4o-mini for openai, llama3.1 for ollama).")
    p.add_argument("--alpha", type=float, default=DEFAULT_ALPHA,
                   help="Weight of the rule score in the blend (0..1). Default 0.6.")
    p.add_argument("--ollama-host", default=os.getenv("OLLAMA_HOST", DEFAULT_OLLAMA_HOST),
                   help="Ollama server URL.")
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    if not (0.0 <= args.alpha <= 1.0):
        console.print("[red]--alpha must be between 0 and 1.[/]")
        return 2

    top = run_pipeline()
    if not top:
        return 1

    console.rule(f"[bold magenta]LLM Re-Rank ({args.provider}, alpha={args.alpha})")
    try:
        ranked = rerank(
            top,
            provider=args.provider,
            model=args.model,
            alpha=args.alpha,
            ollama_host=args.ollama_host,
        )
    except Exception as e:
        console.print(f"[red]LLM re-rank failed: {e}[/]")
        console.print("[yellow]Falling back to rule ranking.[/]")
        return 3

    _render(ranked)
    _save(ranked, meta={
        "provider": args.provider,
        "model": args.model or ("env-default"),
        "alpha": args.alpha,
        "candidates": len(top),
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())


