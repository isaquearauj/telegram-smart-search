"""Automated AI filter suggestions and deep alert reviews using the local agy CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .report_html import brl
from .textutil import normalize

DEFAULT_MODEL = "gemini-4-neon-medium"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT = 45


@dataclass(frozen=True)
class FilterSuggestion:
    exclude: list[str]
    min_price: int  # centavos (0 = disabled)
    tip: str
    aliases: list[str] = ()  # type: ignore[assignment]


@dataclass(frozen=True)
class AlertReview:
    status: str  # "otimo" | "pode_melhorar" | "atencao"
    summary: str
    market_note: str
    aliases: list[str]
    exclude: list[str]
    include: list[str]
    min_price: int  # centavos
    suggested_ceiling: int  # centavos (0 = keep current)


def _resolve_agy() -> str | None:
    configured = os.getenv("TGSEARCH_AI_CMD", "").strip()
    if configured:
        return configured if Path(configured).is_file() else shutil.which(configured)
    local_bin = Path.home() / ".local/bin/agy"
    if local_bin.is_file():
        return str(local_bin)
    return shutil.which("agy")


def _extract_json(raw: str) -> dict | None:
    text = raw.strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _run_agy(prompt: str, *, timeout: int = DEFAULT_TIMEOUT) -> dict | None:
    if os.getenv("TGSEARCH_DISABLE_AI", "").strip() == "1":
        return None
    agy = _resolve_agy()
    if not agy:
        return None
    model = os.getenv("TGSEARCH_AI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    effort = os.getenv("TGSEARCH_AI_EFFORT", DEFAULT_EFFORT).strip() or DEFAULT_EFFORT
    print_timeout = f"{max(20, timeout - 5)}s"

    cmd = [
        agy,
        "--model",
        model,
        "--effort",
        effort,
        "--disable-slash-commands",
        "--print-timeout",
        print_timeout,
        f"--print={prompt}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd="/tmp",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _extract_json(proc.stdout)


def _clean_terms(raw: object, *, forbidden: set[str] | None = None, limit: int = 12) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = normalize(item).strip()[:45]
        if not cleaned or (forbidden and cleaned in forbidden):
            continue
        if cleaned not in out:
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _build_prompt(product: str, ceiling_cents: int) -> str:
    ceiling_str = brl(Decimal(ceiling_cents) / 100)
    return (
        "Você configura filtros anti-ruído para um monitor de ofertas de canais brasileiros "
        "do Telegram.\n"
        f'Produto alvo: "{product}"\n'
        f"Preço teto do usuário: {ceiling_str}\n\n"
        "Responda APENAS com um objeto JSON válido (sem markdown, sem texto extra) no formato:\n"
        '{"aliases": ["var1", "var2"], "exclude": ["termo1", "termo2"], "min_price": 500, '
        '"tip": "resumo curto em português"}\n\n'
        "Regras:\n"
        "- aliases: de 0 a 4 variações alternativas curtas de busca caso o nome tenha hífen, "
        "marca opcional ou código de modelo (ex: para 'Parafusadeira TB-21PX', use "
        "['tb-21px', 'tb 21px', 'tb21px']; para 'Philips SHP9500', use ['shp9500', 'shp 9500']). "
        "Use só termos bem específicos que identifiquem o produto sem gerar lixo.\n"
        "- exclude: de 4 a 10 palavras/expressões curtas em minúsculas e sem acento para bloquear "
        "falsos positivos comuns desse produto em canais de promoção (ex: acessórios, capas, "
        "kits/PCs montados, modelos/variantes erradas, usados/seminovos). Nunca inclua "
        "palavras que fazem parte do próprio produto alvo nem palavras soltas que aparecem "
        "em títulos reais (ex: nunca use 'cooler' sozinho pois CPUs dizem "
        "'sem cooler' — prefira 'water cooler'/'air cooler'; para acessórios "
        "baratos confie no min_price).\n"
        "- min_price: inteiro em reais (sem centavos) abaixo do qual uma oferta desse produto "
        "quase certamente é acessório ou erro (use cerca de 25% a 40% do teto, ou 0 se o teto "
        "for menor que R$ 150).\n"
        "- tip: 1 frase curta em português (até 130 caracteres) explicando o que os bloqueios "
        "evitam."
    )


def suggest_filters(product: str, ceiling_cents: int) -> FilterSuggestion | None:
    """Invoke local agy CLI to suggest aliases, exclude terms, and minimum plausible price."""
    data = _run_agy(_build_prompt(product, ceiling_cents), timeout=40)
    if not data:
        return None

    product_tokens = set(normalize(product).split())
    exclude = _clean_terms(data.get("exclude"), forbidden=product_tokens, limit=12)
    aliases = _clean_terms(data.get("aliases"), limit=5)

    min_price_cents = 0
    raw_min = data.get("min_price")
    if isinstance(raw_min, (int, float)) and raw_min > 0:
        candidate = int(round(raw_min)) * 100
        if 0 < candidate <= int(ceiling_cents * 0.75):
            min_price_cents = candidate

    raw_tip = data.get("tip")
    tip = raw_tip.strip()[:160] if isinstance(raw_tip, str) else ""

    if not exclude and not min_price_cents and not aliases:
        return None
    return FilterSuggestion(exclude=exclude, min_price=min_price_cents, tip=tip, aliases=aliases)


def _build_review_prompt(
    label: str,
    product_key: str,
    ceiling_cents: int,
    cfg: dict,
    audit_data: dict,
) -> str:
    ceiling_str = brl(Decimal(ceiling_cents) / 100)
    min_p = int(cfg.get("min_price") or 0)
    matched_samples: Sequence[str] = audit_data.get("matched_samples") or ()
    missed_samples: Sequence[str] = audit_data.get("missed_samples") or ()
    stats = audit_data.get("stats") or {}

    matched_block = "\n".join(f"  - {s}" for s in matched_samples[:8]) or "  (nenhum)"
    missed_block = "\n".join(f"  - {s}" for s in missed_samples[:8]) or "  (nenhum)"
    stats_line = (
        f"total_analisados={stats.get('total', 0)}, casaram={stats.get('matched', 0)}, "
        f"filtrados={stats.get('missed', 0)}, "
        f"menor={stats.get('min_brl', 'N/A')}, mediana={stats.get('median_brl', 'N/A')}, "
        f"maior={stats.get('max_brl', 'N/A')}"
    )

    return (
        "Você é um auditor especialista de um monitor brasileiro de ofertas no Telegram.\n"
        "Revise o alerta abaixo com base nos posts REAIS dos canais do usuário e no mercado BR:\n\n"
        f'Nome do alerta: "{label}" (tipo interno: {product_key})\n'
        f"Teto atual: {ceiling_str}\n"
        f"Modo: {cfg.get('mode', 'smart')} | block_used: {cfg.get('block_used', True)} | "
        f"require_url: {cfg.get('require_url', False)}\n"
        f"Preço mínimo atual: {brl(Decimal(min_p) / 100) if min_p else 'desativado'}\n"
        f"Aliases atuais: {cfg.get('aliases') or []}\n"
        f"Palavras obrigatórias atuais: {cfg.get('include') or []}\n"
        f"Palavras bloqueadas atuais: {cfg.get('exclude') or []}\n\n"
        f"Estatísticas reais nos canais (últimos 6 meses): {stats_line}\n"
        f"Exemplos que CASARAM com o alerta atual:\n{matched_block}\n"
        f"Exemplos relacionados que NÃO casaram (filtrados/rejeitados):\n{missed_block}\n\n"
        "Responda APENAS com um objeto JSON válido (sem markdown) no formato:\n"
        "{\n"
        '  "status": "otimo|pode_melhorar|atencao",\n'
        '  "summary": "2 a 3 frases curtas e diretas em português avaliando nome, filtros e '
        'risco de perder ofertas reais ou receber lixo.",\n'
        '  "market_note": "1 frase curta avaliando se o teto atual faz sentido frente ao mercado '
        'e aos preços vistos nos canais.",\n'
        '  "aliases": ["variacao1", "variacao2"],\n'
        '  "exclude": ["bloqueio1", "bloqueio2"],\n'
        '  "include": [],\n'
        '  "min_price": 0,\n'
        '  "suggested_ceiling": 0\n'
        "}\n\n"
        "Regras importantes:\n"
        "- Se o produto já tiver perfil dedicado (rx7600, rx7600xt, 17, 17e, ddr5_16gb), "
        "mantenha aliases=[] a menos que realmente falte algo.\n"
        "- Para produtos custom (fones, parafusadeiras, CPUs, eletrônicos, eletrodomésticos), "
        "sugira aliases curtos e específicos (ex: código do modelo com/sem hífen/espaço) para "
        "evitar perder anúncios que omitem a marca ou mudam a grafia.\n"
        "- NUNCA coloque em exclude palavras que aparecem em anúncios legítimos do próprio "
        "produto (ex: 'cooler' para CPU, 'bateria' para parafusadeira com bateria, 'cabo' para "
        "fone com fio, 'kit' para 'kit de memória 1x16GB'). Use expressões compostas seguras "
        "('bateria avulsa', 'capa para', 'earpad', 'maleta vazia') e confie no min_price.\n"
        "- min_price: inteiro em reais (sem centavos), 0 se teto < R$ 120.\n"
        "- suggested_ceiling: inteiro em reais SOMENTE se o teto atual estiver claramente fora da "
        "realidade de mercado (muito baixo ou muito alto); caso o teto atual já seja bom, use 0."
    )


def _clip_text(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return f"{cut}…"


def review_alert(
    label: str,
    product_key: str,
    ceiling_cents: int,
    cfg: dict,
    audit_data: dict,
) -> AlertReview | None:
    """Run a deep AI audit of an existing alert using real channel data + agy (Neon Medium)."""
    prompt = _build_review_prompt(label, product_key, ceiling_cents, cfg, audit_data)
    data = _run_agy(prompt, timeout=55)
    if not data:
        return None

    status = str(data.get("status") or "pode_melhorar").strip().casefold()
    if status not in {"otimo", "pode_melhorar", "atencao"}:
        status = "pode_melhorar"
    summary = _clip_text(str(data.get("summary") or ""), 900)
    market_note = _clip_text(str(data.get("market_note") or ""), 450)
    if not summary:
        return None

    product_tokens = set(normalize(label).split())
    aliases = _clean_terms(data.get("aliases"), limit=6)
    exclude = _clean_terms(data.get("exclude"), forbidden=product_tokens, limit=15)
    include = _clean_terms(data.get("include"), limit=6)

    min_price_cents = 0
    raw_min = data.get("min_price")
    if isinstance(raw_min, (int, float)) and raw_min > 0:
        cand = int(round(raw_min)) * 100
        if 0 < cand <= int(ceiling_cents * 0.75):
            min_price_cents = cand

    suggested_ceiling = 0
    raw_ceil = data.get("suggested_ceiling")
    if isinstance(raw_ceil, (int, float)) and raw_ceil > 0:
        cand_c = int(round(raw_ceil)) * 100
        if cand_c != ceiling_cents and 1000 <= cand_c <= 100000000:
            suggested_ceiling = cand_c

    return AlertReview(
        status=status,
        summary=summary,
        market_note=market_note,
        aliases=aliases,
        exclude=exclude,
        include=include,
        min_price=min_price_cents,
        suggested_ceiling=suggested_ceiling,
    )
