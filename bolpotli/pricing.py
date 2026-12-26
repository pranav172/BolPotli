"""Centralized, configurable provider cost estimation (NOT actual Sarvam billing).

All figures are conservative estimates used for local budget protection.
Always verify real debits in the Sarvam dashboard.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class PricingConfig:
    saaras_inr_per_min: float = 0.49
    sarvam_105b_in_per_mtok: float = 10.0
    sarvam_105b_out_per_mtok: float = 25.0
    translate_inr_per_kchar: float = 2.0
    bulbul_inr_per_kchar: float = 2.0
    min_stt_reserve_inr: float = 0.25
    min_llm_reserve_inr: float = 0.08
    min_tts_reserve_inr: float = 0.06
    min_translate_reserve_inr: float = 0.05


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def get_pricing_config() -> PricingConfig:
    return PricingConfig(
        saaras_inr_per_min=_env_float("BOLPOTLI_PRICE_SAARAS_PER_MIN", 0.49),
        sarvam_105b_in_per_mtok=_env_float("BOLPOTLI_PRICE_105B_IN_MTOK", 10.0),
        sarvam_105b_out_per_mtok=_env_float("BOLPOTLI_PRICE_105B_OUT_MTOK", 25.0),
        translate_inr_per_kchar=_env_float("BOLPOTLI_PRICE_TRANSLATE_KCHAR", 2.0),
        bulbul_inr_per_kchar=_env_float("BOLPOTLI_PRICE_BULBUL_KCHAR", 2.0),
    )


def estimate_stt_inr(duration_ms: int | None = None, *, conservative: bool = True) -> float:
    cfg = get_pricing_config()
    if duration_ms and duration_ms > 0:
        mins = max(duration_ms / 60000.0, 0.25 if conservative else 0.0)
        est = mins * cfg.saaras_inr_per_min
    else:
        # Unknown duration: assume 30s REST max for conservative reservation
        est = 0.5 * cfg.saaras_inr_per_min
    return round(max(est, cfg.min_stt_reserve_inr if conservative else 0.01), 4)


def estimate_llm_inr(input_tokens: int = 2000, output_tokens: int = 800, *, conservative: bool = True) -> float:
    cfg = get_pricing_config()
    est = (input_tokens / 1_000_000.0) * cfg.sarvam_105b_in_per_mtok + (
        output_tokens / 1_000_000.0
    ) * cfg.sarvam_105b_out_per_mtok
    return round(max(est, cfg.min_llm_reserve_inr if conservative else 0.001), 4)


def estimate_tts_inr(char_count: int = 150, *, conservative: bool = True) -> float:
    cfg = get_pricing_config()
    est = (max(0, char_count) / 1000.0) * cfg.bulbul_inr_per_kchar
    return round(max(est, cfg.min_tts_reserve_inr if conservative else 0.001), 4)


def estimate_translate_inr(char_count: int = 200, *, conservative: bool = True) -> float:
    cfg = get_pricing_config()
    est = (max(0, char_count) / 1000.0) * cfg.translate_inr_per_kchar
    return round(max(est, cfg.min_translate_reserve_inr if conservative else 0.001), 4)
