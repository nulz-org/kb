"""Compatibility re-export shim for ``kb_core.calc``."""

from __future__ import annotations

from kb_core.calc import (
    CALCULATORS,
    FUEL_E0,
    FUEL_E100,
    GAMMA_AIR,
    R_AIR,
    RHO_AIR_0_G_L,
    calc_air_mass,
    calc_diesel_eoi,
    calc_ethanol,
    calc_injector,
    calc_knock_freq,
    calc_maf_scale,
    calc_torque_power,
    calc_turbo,
    format_calc_markdown,
    run_calculator,
)

__all__ = [
    "CALCULATORS",
    "FUEL_E0",
    "FUEL_E100",
    "GAMMA_AIR",
    "RHO_AIR_0_G_L",
    "R_AIR",
    "calc_air_mass",
    "calc_diesel_eoi",
    "calc_ethanol",
    "calc_injector",
    "calc_knock_freq",
    "calc_maf_scale",
    "calc_torque_power",
    "calc_turbo",
    "format_calc_markdown",
    "run_calculator",
]
