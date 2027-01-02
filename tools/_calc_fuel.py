"""Compatibility re-export shim for ``kb_core._calc_fuel``."""

from __future__ import annotations

from kb_core._calc_fuel import (
    BALLISTIC_PW_MS,
    FUEL_E0,
    FUEL_E100,
    GAMMA_AIR,
    HIGH_ETHANOL_PCT,
    HIGH_FUEL_MASS_RATIO,
    IDC_HARD_CEILING_PCT,
    IDC_SAFE_CEILING_PCT,
    R_AIR,
    RHO_AIR_0_G_L,
    _nonneg,
    _pos,
    _unit_interval,
    calc_air_mass,
    calc_ethanol,
    calc_injector,
    calc_knock_freq,
)

__all__ = [
    "BALLISTIC_PW_MS",
    "FUEL_E0",
    "FUEL_E100",
    "GAMMA_AIR",
    "HIGH_ETHANOL_PCT",
    "HIGH_FUEL_MASS_RATIO",
    "IDC_HARD_CEILING_PCT",
    "IDC_SAFE_CEILING_PCT",
    "RHO_AIR_0_G_L",
    "R_AIR",
    "_nonneg",
    "_pos",
    "_unit_interval",
    "calc_air_mass",
    "calc_ethanol",
    "calc_injector",
    "calc_knock_freq",
]
