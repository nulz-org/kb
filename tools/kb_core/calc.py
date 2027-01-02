"""Zero-dependency engineering calculators grounded in engine-calibration-kb formulas.

Requires Python 3.11+ standard library only. Every equation matches the canonical
definitions in bootstrap/02-formulas-quickref.md and the corresponding KB topics.
"""

from __future__ import annotations

import math
from typing import Any

from ._calc_fuel import (
    FUEL_E0,
    FUEL_E100,
    GAMMA_AIR,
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

HIGH_COMPRESSOR_PR = 3.2
HIGH_COMP_OUTLET_C = 180.0
DIESEL_EOI_SAFE_DEG = 22.0
DIESEL_EOI_CAUTION_DEG = 26.0
DIESEL_EOI_WARN_DEG = 25.0
DIESEL_SOI_EARLY_DEG = 26.0
DIESEL_SMOKE_LAMBDA_MIN = 1.15
BMEP_LOW_BAR = 9.0
BMEP_STREET_NA_BAR = 13.3
BMEP_RACE_NA_BAR = 15.5


def calc_turbo(  # noqa: PLR0913, PLR0917
    map_kpa: float,
    baro_kpa: float = 101.325,
    dp_filter_kpa: float = 2.0,
    dp_ic_kpa: float = 5.0,
    dp_throttle_kpa: float = 0.0,
    t_in_c: float = 25.0,
    eta_comp: float = 0.72,
    eps_ic: float = 0.75,
    t_amb_c: float | None = None,
    maf_g_s: float | None = None,
) -> dict[str, Any]:
    """Turbocharger compressor PR, discharge temperature, intercooler outlet, and corrected flow."""
    p_map = _pos(map_kpa, "map_kpa")
    p_baro = _pos(baro_kpa, "baro_kpa")
    dp_f = _nonneg(dp_filter_kpa, "dp_filter_kpa")
    dp_ic = _nonneg(dp_ic_kpa, "dp_ic_kpa")
    dp_th = _nonneg(dp_throttle_kpa, "dp_throttle_kpa")
    eta = _unit_interval(eta_comp, "eta_comp", allow_zero=False, allow_one=True)
    eps = _unit_interval(eps_ic, "eps_ic", allow_zero=True, allow_one=True)

    p1_kpa = p_baro - dp_f
    if p1_kpa <= 0.0:
        raise ValueError("baro_kpa - dp_filter_kpa must be > 0")
    p2_kpa = p_map + dp_ic + dp_th
    pr = p2_kpa / p1_kpa

    t1_k = float(t_in_c) + 273.15
    t_amb_k = float(t_in_c if t_amb_c is None else t_amb_c) + 273.15
    if t1_k <= 0.0 or t_amb_k <= 0.0:
        raise ValueError("Temperatures must be > 0 K")

    exp = (GAMMA_AIR - 1.0) / GAMMA_AIR
    t2_isen_k = t1_k * (pr**exp)
    t2_k = t1_k * (1.0 + ((pr**exp) - 1.0) / eta)
    t_ic_out_k = t2_k - eps * (t2_k - t_amb_k)
    density_ratio = (p_map / p_baro) * (t_amb_k / t_ic_out_k)

    results: dict[str, Any] = {
        "p1_inlet_abs_kpa": round(p1_kpa, 2),
        "p2_comp_out_abs_kpa": round(p2_kpa, 2),
        "boost_gauge_kpa": round(p_map - p_baro, 2),
        "boost_gauge_bar": round((p_map - p_baro) / 100.0, 3),
        "pressure_ratio": round(pr, 3),
        "t_comp_out_isentropic_c": round(t2_isen_k - 273.15, 1),
        "t_comp_out_c": round(t2_k - 273.15, 1),
        "t_ic_out_c": round(t_ic_out_k - 273.15, 1),
        "ic_temp_drop_c": round(t2_k - t_ic_out_k, 1),
        "charge_density_ratio_vs_amb": round(density_ratio, 3),
    }

    if maf_g_s is not None:
        m_dot = _pos(maf_g_s, "maf_g_s")
        # SAE J1826 reference: T_ref = 298.15 K (25 C), P_ref = 100.0 kPa
        m_dot_cor_g_s = m_dot * math.sqrt(t1_k / 298.15) / (p1_kpa / 100.0)
        comp_power_kw = (m_dot / 1000.0) * 1.005 * (t2_k - t1_k)
        results["maf_corrected_g_s"] = round(m_dot_cor_g_s, 2)
        results["maf_corrected_lb_min"] = round(m_dot_cor_g_s * 0.132277, 2)
        results["compressor_power_kw"] = round(comp_power_kw, 2)

    warnings: list[str] = []
    if pr > HIGH_COMPRESSOR_PR:
        warnings.append(
            f"High compressor PR ({pr:.2f}): verify turbo overspeed, surge, and EMP/MAP limits."
        )
    if (t2_k - 273.15) > HIGH_COMP_OUTLET_C:
        warnings.append(
            f"Compressor outlet temp {t2_k - 273.15:.1f} C is near aluminum wheel "
            "thermal ceiling (~180-200 C)."
        )

    return {
        "calculator": "turbo",
        "topic_refs": ["turbo_compressor_turbine_maps", "bov_recirc_and_fi_thermal_protection"],
        "inputs": {
            "map_kpa": p_map,
            "baro_kpa": p_baro,
            "dp_filter_kpa": dp_f,
            "dp_ic_kpa": dp_ic,
            "dp_throttle_kpa": dp_th,
            "t_in_c": float(t_in_c),
            "eta_comp": eta,
            "eps_ic": eps,
            "t_amb_c": float(t_in_c if t_amb_c is None else t_amb_c),
            "maf_g_s": maf_g_s,
        },
        "results": results,
        "warnings": warnings,
    }


def calc_diesel_eoi(  # noqa: PLR0913, PLR0917
    rpm: float,
    duration_us: float,
    soi_btdc: float,
    iq_mg: float | None = None,
    cylinders: int = 4,
    bsfc_g_kwh: float = 215.0,
    air_mg_stroke: float | None = None,
) -> dict[str, Any]:
    """Diesel injection duration in crank degrees, EOI [deg ATDC], smoke AFR, and power estimate."""
    rpm_v = _pos(rpm, "rpm")
    dur_us = _pos(duration_us, "duration_us")
    soi = float(soi_btdc)
    n_cyl = int(_pos(cylinders, "cylinders"))
    bsfc = _pos(bsfc_g_kwh, "bsfc_g_kwh")

    deg_per_ms = 0.006 * rpm_v
    dur_ms = dur_us / 1000.0
    dur_deg = dur_ms * deg_per_ms
    eoi_atdc = dur_deg - soi

    if eoi_atdc <= DIESEL_EOI_SAFE_DEG:
        eoi_status = "safe"
    elif eoi_atdc <= DIESEL_EOI_CAUTION_DEG:
        eoi_status = "caution"
    else:
        eoi_status = "high_egt_soot_risk"

    results: dict[str, Any] = {
        "deg_per_ms": round(deg_per_ms, 3),
        "duration_ms": round(dur_ms, 4),
        "duration_deg": round(dur_deg, 2),
        "eoi_atdc_deg": round(eoi_atdc, 2),
        "eoi_status": eoi_status,
    }

    warnings: list[str] = []
    if eoi_atdc > DIESEL_EOI_WARN_DEG:
        warnings.append(
            f"EOI {eoi_atdc:.1f} deg ATDC exceeds ~25 deg ATDC ceiling: "
            "high soot and pre-turbine EGT risk."
        )
    if soi > DIESEL_SOI_EARLY_DEG:
        warnings.append(
            f"SOI {soi:.1f} deg BTDC is very early: verify Peak Cylinder Pressure (PCP) margin."
        )

    if iq_mg is not None:
        iq = _pos(iq_mg, "iq_mg")
        fuel_g_s = (iq * rpm_v * n_cyl) / 120_000_000.0
        fuel_g_h = fuel_g_s * 3600.0
        est_power_kw = fuel_g_h / bsfc
        est_torque_nm = (est_power_kw * 9549.0) / rpm_v
        results["fuel_flow_total_g_s"] = round(fuel_g_s, 3)
        results["est_power_kw"] = round(est_power_kw, 1)
        results["est_torque_nm"] = round(est_torque_nm, 1)

        if air_mg_stroke is not None:
            air_mg = _pos(air_mg_stroke, "air_mg_stroke")
            afr = air_mg / iq
            lam = afr / 14.5
            results["afr"] = round(afr, 2)
            results["lambda"] = round(lam, 3)
            if lam < DIESEL_SMOKE_LAMBDA_MIN:
                warnings.append(
                    f"Diesel lambda {lam:.2f} (AFR {afr:.1f}) is below 1.15 smoke limit: "
                    "expect black soot and rising EGT."
                )

    return {
        "calculator": "diesel_eoi",
        "topic_refs": ["diesel_soi_duration_eoi_calibration", "bosch_edc_torque_smoke_iq_chain"],
        "inputs": {
            "rpm": rpm_v,
            "duration_us": dur_us,
            "soi_btdc": soi,
            "iq_mg": iq_mg,
            "cylinders": n_cyl,
            "bsfc_g_kwh": bsfc,
            "air_mg_stroke": air_mg_stroke,
        },
        "results": results,
        "warnings": warnings,
    }


def calc_maf_scale(
    d_old_mm: float,
    d_new_mm: float,
    maf_old_g_s: float | None = None,
) -> dict[str, Any]:
    """Initial cross-sectional area-ratio MAF transfer scaling for housing diameter change."""
    d_old = _pos(d_old_mm, "d_old_mm")
    d_new = _pos(d_new_mm, "d_new_mm")

    area_ratio = (d_new / d_old) ** 2
    results: dict[str, Any] = {
        "diameter_ratio": round(d_new / d_old, 4),
        "area_multiplier": round(area_ratio, 4),
        "flow_delta_pct": round((area_ratio - 1.0) * 100.0, 2),
    }
    if maf_old_g_s is not None:
        m_old = _nonneg(maf_old_g_s, "maf_old_g_s")
        results["maf_new_est_g_s"] = round(m_old * area_ratio, 3)

    return {
        "calculator": "maf_scale",
        "topic_refs": ["maf_alpha_n_hybrid_load", "airflow_pressure_temp_sensors"],
        "inputs": {
            "d_old_mm": d_old,
            "d_new_mm": d_new,
            "maf_old_g_s": maf_old_g_s,
        },
        "results": results,
        "notes": [
            "Area-ratio scaling (D_new / D_old)^2 is a starting estimate only.",
            (
                "Always verify and trim the MAF transfer curve cell-by-cell"
                " against wideband O2 after installation."
            ),
        ],
    }


def calc_torque_power(
    rpm: float,
    torque_nm: float | None = None,
    power_kw: float | None = None,
    disp_l: float | None = None,
    fuel_g_s: float | None = None,
) -> dict[str, Any]:
    """Convert between torque, power (kW/hp), 4-stroke BMEP, and BSFC."""
    rpm_v = _pos(rpm, "rpm")
    if torque_nm is not None and power_kw is None:
        t_nm = _pos(torque_nm, "torque_nm")
        p_kw = (t_nm * rpm_v) / 9549.2966
    elif power_kw is not None and torque_nm is None:
        p_kw = _pos(power_kw, "power_kw")
        t_nm = (p_kw * 9549.2966) / rpm_v
    else:
        raise ValueError("Provide exactly one of torque_nm or power_kw.")

    results: dict[str, Any] = {
        "rpm": rpm_v,
        "torque_nm": round(t_nm, 2),
        "torque_lbft": round(t_nm * 0.737562, 2),
        "power_kw": round(p_kw, 2),
        "power_hp_mech": round(p_kw * 1.341022, 2),
        "power_ps_metric": round(p_kw * 1.359622, 2),
    }

    if disp_l is not None:
        v_disp = _pos(disp_l, "disp_l")
        # 4-stroke: BMEP [bar] = 4 * pi * T [Nm] / (V_disp [L] * 100)
        bmep_bar = (4.0 * math.pi * t_nm) / (v_disp * 100.0)
        results["bmep_bar"] = round(bmep_bar, 2)
        results["specific_power_kw_per_l"] = round(p_kw / v_disp, 2)
        results["specific_torque_nm_per_l"] = round(t_nm / v_disp, 2)
        if bmep_bar < BMEP_LOW_BAR:
            regime = "part_load_or_low_bmep"
        elif bmep_bar <= BMEP_STREET_NA_BAR:
            regime = "street_naturally_aspirated"
        elif bmep_bar <= BMEP_RACE_NA_BAR:
            regime = "race_na_or_mild_boost"
        else:
            regime = "forced_induction"
        results["bmep_regime"] = regime

    if fuel_g_s is not None:
        f_g_s = _pos(fuel_g_s, "fuel_g_s")
        bsfc = (f_g_s * 3600.0) / p_kw
        results["bsfc_g_kwh"] = round(bsfc, 1)

    return {
        "calculator": "torque_power",
        "topic_refs": ["otto_atkinson_miller_cycles", "oem_torque_structure_coordination"],
        "inputs": {
            "rpm": rpm_v,
            "torque_nm": torque_nm,
            "power_kw": power_kw,
            "disp_l": disp_l,
            "fuel_g_s": fuel_g_s,
        },
        "results": results,
    }


CALCULATORS: dict[str, dict[str, Any]] = {
    "knock_freq": {
        "fn": calc_knock_freq,
        "summary": (
            "Draper 1st-4th cylinder acoustic knock frequencies"
            " and suggested bandpass window from bore_mm."
        ),
        "required": ["bore_mm"],
        "optional": ["c_sound_m_s"],
    },
    "injector": {
        "fn": calc_injector,
        "summary": (
            "Bernoulli dP injector flow scaling, effective/total PW, IDC%, and Bosch KRKTE."
        ),
        "required": ["rated_cc_min"],
        "optional": [
            "dp_rated_bar",
            "dp_actual_bar",
            "rho_fuel_g_cc",
            "rpm",
            "fuel_mg_stroke",
            "dead_time_ms",
            "spw_adder_ms",
            "disp_l",
            "cylinders",
            "afr_stoich",
        ],
    },
    "ethanol": {
        "fn": calc_ethanol,
        "summary": (
            "Flex-fuel E0-E100 stoichiometry, density, LHV,"
            " latent heat, and mass/volume flow ratios."
        ),
        "required": ["e_pct"],
        "optional": ["base_pct", "lambda_target"],
    },
    "air_mass": {
        "fn": calc_air_mass,
        "summary": (
            "4-stroke cylinder air mass (mg/stroke), load (g/rev, rl%),"
            " MAF, and target fuel mass (SD or MAF)."
        ),
        "required": ["cylinders"],
        "optional": [
            "disp_l",
            "map_kpa",
            "ve",
            "iat_c",
            "ect_c",
            "c_blend",
            "maf_g_s",
            "rpm",
            "afr_stoich",
            "lambda_target",
        ],
    },
    "turbo": {
        "fn": calc_turbo,
        "summary": (
            "Compressor pressure ratio, isentropic/actual outlet temp,"
            " intercooler outlet temp, and corrected MAF."
        ),
        "required": ["map_kpa"],
        "optional": [
            "baro_kpa",
            "dp_filter_kpa",
            "dp_ic_kpa",
            "dp_throttle_kpa",
            "t_in_c",
            "eta_comp",
            "eps_ic",
            "t_amb_c",
            "maf_g_s",
        ],
    },
    "diesel_eoi": {
        "fn": calc_diesel_eoi,
        "summary": (
            "Diesel injection duration [deg CA], EOI [deg ATDC],"
            " smoke AFR/lambda, and BSFC power/torque sanity check."
        ),
        "required": ["rpm", "duration_us", "soi_btdc"],
        "optional": ["iq_mg", "cylinders", "bsfc_g_kwh", "air_mg_stroke"],
    },
    "maf_scale": {
        "fn": calc_maf_scale,
        "summary": (
            "Cross-sectional area-ratio starting estimate"
            " (D_new / D_old)^2 for MAF housing scaling."
        ),
        "required": ["d_old_mm", "d_new_mm"],
        "optional": ["maf_old_g_s"],
    },
    "torque_power": {
        "fn": calc_torque_power,
        "summary": (
            "Convert torque <-> power (kW/hp/PS), 4-stroke BMEP [bar], specific output, and BSFC."
        ),
        "required": ["rpm"],
        "optional": ["torque_nm", "power_kw", "disp_l", "fuel_g_s"],
    },
}


def run_calculator(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a named calculator with validated keyword arguments."""
    if name not in CALCULATORS:
        valid = ", ".join(sorted(CALCULATORS))
        raise KeyError(f"Unknown calculator '{name}'. Available: {valid}")
    spec = CALCULATORS[name]
    allowed = set(spec["required"]) | set(spec["optional"])
    unknown = sorted(k for k in params if k not in allowed)
    if unknown:
        raise ValueError(f"Unknown parameter(s) for '{name}': {', '.join(unknown)}")
    missing = [k for k in spec["required"] if k not in params or params[k] is None]
    if missing:
        raise ValueError(f"Missing required parameter(s) for '{name}': {', '.join(missing)}")
    cleaned = {k: v for k, v in params.items() if v is not None}
    fn = spec["fn"]
    return dict(fn(**cleaned))


def format_calc_markdown(payload: dict[str, Any]) -> str:
    """Render a calculator result dictionary as clean ASCII Markdown."""
    lines = [f"# Calculator: `{payload['calculator']}`"]
    if payload.get("topic_refs"):
        refs = ", ".join(f"`{r}`" for r in payload["topic_refs"])
        lines.append(f"KB topics: {refs}")
    lines.append("\n## Results")
    lines.extend(f"- `{k}`: `{v}`" for k, v in payload["results"].items())
    if payload.get("warnings"):
        lines.append("\n## Warnings")
        lines.extend(f"- WARNING: {w}" for w in payload["warnings"])
    if payload.get("notes"):
        lines.append("\n## Notes")
        lines.extend(f"- {n}" for n in payload["notes"])
    return "\n".join(lines)
