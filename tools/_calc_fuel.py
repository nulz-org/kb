"""Combustion, fuel-blending, injector, and cylinder air-mass engineering calculators."""

from __future__ import annotations

import math
from typing import Any

# Physical constants (SI / automotive standard)
R_AIR = 287.05  # J / (kg * K)
GAMMA_AIR = 1.4
RHO_AIR_0_G_L = 1.2929  # Dry air density at 0 C, 1013.25 mbar (Bosch rl reference)

# Calibration safety / regime thresholds
BALLISTIC_PW_MS = 1.8
IDC_HARD_CEILING_PCT = 90.0
IDC_SAFE_CEILING_PCT = 85.0
HIGH_ETHANOL_PCT = 50.0
HIGH_FUEL_MASS_RATIO = 1.25

# Reference fuel properties (matching bootstrap/02-formulas-quickref.md & ethanol topic)
FUEL_E0 = {
    "afr_stoich": 14.7,
    "rho_g_cc": 0.745,
    "lhv_mj_kg": 43.4,
    "latent_kj_kg": 350.0,
}
FUEL_E100 = {
    "afr_stoich": 9.0,
    "rho_g_cc": 0.789,
    "lhv_mj_kg": 26.8,
    "latent_kj_kg": 840.0,
}


def _pos(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be > 0 (got {value})")
    return val


def _nonneg(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{name} must be >= 0 (got {value})")
    return val


def _unit_interval(
    value: float,
    name: str,
    *,
    allow_zero: bool = True,
    allow_one: bool = True,
) -> float:
    val = float(value)
    lo_ok = val >= 0.0 if allow_zero else val > 0.0
    hi_ok = val <= 1.0 if allow_one else val < 1.0
    if not math.isfinite(val) or not (lo_ok and hi_ok):
        raise ValueError(f"{name} out of range [0, 1] (got {value})")
    return val


def calc_knock_freq(
    bore_mm: float,
    c_sound_m_s: float = 978.0,
) -> dict[str, Any]:
    """Draper cylinder acoustic knock resonance modes for a given bore diameter."""
    b_mm = _pos(bore_mm, "bore_mm")
    c_s = _pos(c_sound_m_s, "c_sound_m_s")

    # 1st circumferential mode eigenvalue alpha_1,0 = 1.8412
    f1_khz = (1.8412 * c_s) / (math.pi * b_mm)
    f1_low_khz = (1.8412 * 950.0) / (math.pi * b_mm)
    f1_high_khz = (1.8412 * 1050.0) / (math.pi * b_mm)

    modes = {
        "mode_1_circumferential_khz": round(f1_khz, 2),
        "mode_2_khz": round(f1_khz * 1.66, 2),
        "mode_3_khz": round(f1_khz * 2.08, 2),
        "mode_4_khz": round(f1_khz * 2.28, 2),
    }
    return {
        "calculator": "knock_freq",
        "topic_refs": ["knock_detonation_lspi_physics", "knock_detection_windowing_filtering"],
        "inputs": {"bore_mm": b_mm, "c_sound_m_s": c_s},
        "results": {
            **modes,
            "typical_mode_1_range_khz": [round(f1_low_khz, 2), round(f1_high_khz, 2)],
            "suggested_bandpass_khz": [round(f1_khz * 0.85, 2), round(f1_khz * 1.15, 2)],
            "min_nyquist_sample_khz": round(modes["mode_4_khz"] * 2.5, 1),
        },
        "notes": [
            (
                "Draper formula f1 ~= 1.8412 * c_sound / (pi * B_mm)"
                " gives a starting bandpass target."
            ),
            (
                "Refine exact center frequency using FFT on logged knock-sensor audio"
                " across knock vs non-knock cycles."
            ),
        ],
    }


def calc_injector(  # noqa: PLR0913, PLR0917
    rated_cc_min: float,
    dp_rated_bar: float = 3.0,
    dp_actual_bar: float | None = None,
    rho_fuel_g_cc: float = 0.745,
    rpm: float | None = None,
    fuel_mg_stroke: float | None = None,
    dead_time_ms: float = 1.0,
    spw_adder_ms: float = 0.0,
    disp_l: float | None = None,
    cylinders: int | None = None,
    afr_stoich: float = 14.7,
) -> dict[str, Any]:
    """SI injector flow scaling (Bernoulli dP), pulse width, IDC, and Bosch KRKTE."""
    q_rated = _pos(rated_cc_min, "rated_cc_min")
    dp_ref = _pos(dp_rated_bar, "dp_rated_bar")
    dp_act = _pos(dp_ref if dp_actual_bar is None else dp_actual_bar, "dp_actual_bar")
    rho = _pos(rho_fuel_g_cc, "rho_fuel_g_cc")
    dt_ms = _nonneg(dead_time_ms, "dead_time_ms")
    spw_ms = float(spw_adder_ms)
    afr = _pos(afr_stoich, "afr_stoich")

    dp_scale = math.sqrt(dp_act / dp_ref)
    q_actual_cc_min = q_rated * dp_scale
    q_mass_g_s = (q_actual_cc_min * rho) / 60.0
    q_mass_mg_ms = q_mass_g_s  # 1 g/s == 1 mg/ms

    results: dict[str, Any] = {
        "dp_flow_multiplier": round(dp_scale, 4),
        "flow_actual_cc_min": round(q_actual_cc_min, 2),
        "flow_actual_lb_hr": round(q_actual_cc_min / 10.5, 2),
        "flow_mass_g_s": round(q_mass_g_s, 4),
        "flow_mass_mg_ms": round(q_mass_mg_ms, 4),
    }
    warnings: list[str] = []

    if fuel_mg_stroke is not None:
        m_fuel = _nonneg(fuel_mg_stroke, "fuel_mg_stroke")
        pw_eff = m_fuel / q_mass_mg_ms
        pw_total = pw_eff + dt_ms + spw_ms
        results["pw_eff_ms"] = round(pw_eff, 4)
        results["pw_total_ms"] = round(pw_total, 4)
        if pw_total < BALLISTIC_PW_MS:
            warnings.append(
                f"Total PW {pw_total:.2f} ms is inside or near the ballistic "
                "short-pulsewidth region (< 1.8-2.0 ms)."
            )
        if rpm is not None:
            rpm_v = _pos(rpm, "rpm")
            t_cycle_ms = 120000.0 / rpm_v
            idc_pct = (pw_total / t_cycle_ms) * 100.0
            results["cycle_time_ms"] = round(t_cycle_ms, 3)
            results["idc_pct"] = round(idc_pct, 2)
            if idc_pct > IDC_HARD_CEILING_PCT:
                warnings.append(
                    f"IDC {idc_pct:.1f}% exceeds 90% hard static ceiling (lean-out risk)."
                )
            elif idc_pct > IDC_SAFE_CEILING_PCT:
                warnings.append(f"IDC {idc_pct:.1f}% exceeds 85% recommended safety ceiling.")
    elif rpm is not None:
        rpm_v = _pos(rpm, "rpm")
        t_cycle_ms = 120000.0 / rpm_v
        max_pw_85 = max(0.0, t_cycle_ms * 0.85 - dt_ms - spw_ms)
        results["cycle_time_ms"] = round(t_cycle_ms, 3)
        results["max_fuel_mg_stroke_at_85_idc"] = round(max_pw_85 * q_mass_mg_ms, 2)

    if disp_l is not None and cylinders is not None:
        v_disp = _pos(disp_l, "disp_l")
        n_cyl = int(_pos(cylinders, "cylinders"))
        v_cyl_l = v_disp / n_cyl
        q_mass_g_ms = q_mass_g_s / 1000.0
        krkte_ms_pct = (RHO_AIR_0_G_L * v_cyl_l) / (100.0 * afr * q_mass_g_ms)
        results["v_cyl_l"] = round(v_cyl_l, 4)
        results["bosch_krkte_ms_per_pct"] = round(krkte_ms_pct, 5)

    return {
        "calculator": "injector",
        "topic_refs": ["injector_characterization_spw", "platform_bosch_motronic_and_edc"],
        "inputs": {
            "rated_cc_min": q_rated,
            "dp_rated_bar": dp_ref,
            "dp_actual_bar": dp_act,
            "rho_fuel_g_cc": rho,
            "rpm": rpm,
            "fuel_mg_stroke": fuel_mg_stroke,
            "dead_time_ms": dt_ms,
            "spw_adder_ms": spw_ms,
            "disp_l": disp_l,
            "cylinders": cylinders,
            "afr_stoich": afr,
        },
        "results": results,
        "warnings": warnings,
    }


def _blend_properties(e_pct: float) -> dict[str, float]:
    v_e = _unit_interval(e_pct / 100.0, "e_pct / 100")
    v_g = 1.0 - v_e
    rho = v_g * FUEL_E0["rho_g_cc"] + v_e * FUEL_E100["rho_g_cc"]
    w_e = (v_e * FUEL_E100["rho_g_cc"]) / rho
    w_g = 1.0 - w_e
    afr_stoich = w_g * FUEL_E0["afr_stoich"] + w_e * FUEL_E100["afr_stoich"]
    lhv = w_g * FUEL_E0["lhv_mj_kg"] + w_e * FUEL_E100["lhv_mj_kg"]
    latent = w_g * FUEL_E0["latent_kj_kg"] + w_e * FUEL_E100["latent_kj_kg"]
    return {
        "v_e": v_e,
        "w_e": w_e,
        "rho_g_cc": rho,
        "afr_stoich": afr_stoich,
        "lhv_mj_kg": lhv,
        "latent_kj_kg": latent,
    }


def calc_ethanol(
    e_pct: float,
    base_pct: float = 0.0,
    lambda_target: float = 1.0,
) -> dict[str, Any]:
    """Gasoline-ethanol blend stoichiometry, density, energy, and flow ratios."""
    lam = _pos(lambda_target, "lambda_target")
    target = _blend_properties(e_pct)
    base = _blend_properties(base_pct)

    mass_ratio = base["afr_stoich"] / target["afr_stoich"]
    vol_ratio = mass_ratio * (base["rho_g_cc"] / target["rho_g_cc"])
    fallback_lambda_mult = mass_ratio

    warnings: list[str] = []
    if e_pct >= HIGH_ETHANOL_PCT:
        warnings.append(
            "High-ethanol blend (>= E50) has low cold volatility below 10-15 C; "
            "increase cold cranking, ASE, and X-tau."
        )
    if mass_ratio > HIGH_FUEL_MASS_RATIO:
        warnings.append(
            f"Requires +{(vol_ratio - 1.0) * 100:.1f}% fuel volume vs E{base_pct:g}; "
            "verify injector IDC and pump/HPFP headroom."
        )

    return {
        "calculator": "ethanol",
        "topic_refs": ["ethanol_e85_flex_fuel_blending", "injector_characterization_spw"],
        "inputs": {
            "e_pct": float(e_pct),
            "base_pct": float(base_pct),
            "lambda_target": lam,
        },
        "results": {
            "ethanol_mass_pct": round(target["w_e"] * 100.0, 2),
            "afr_stoich": round(target["afr_stoich"], 3),
            "afr_at_target_lambda": round(target["afr_stoich"] * lam, 3),
            "density_g_cc": round(target["rho_g_cc"], 4),
            "lhv_mj_kg": round(target["lhv_mj_kg"], 2),
            "latent_heat_kj_kg": round(target["latent_kj_kg"], 1),
            "mass_flow_multiplier_vs_base": round(mass_ratio, 4),
            "mass_flow_delta_pct_vs_base": round((mass_ratio - 1.0) * 100.0, 2),
            "vol_flow_multiplier_vs_base": round(vol_ratio, 4),
            "vol_flow_delta_pct_vs_base": round((vol_ratio - 1.0) * 100.0, 2),
            "sensor_fault_fallback_lambda_multiplier": round(fallback_lambda_mult, 4),
        },
        "warnings": warnings,
    }


def _calc_air_mass_sd(  # noqa: PLR0913
    n_cyl: int,
    disp_l: float,
    map_kpa: float,
    *,
    ve: float,
    iat_c: float,
    ect_c: float | None,
    c_blend: float,
    rpm: float | None,
) -> dict[str, Any]:
    v_disp = _pos(disp_l, "disp_l")
    p_map_pa = _pos(map_kpa, "map_kpa") * 1000.0
    ve_val = _pos(ve, "ve")
    t_iat_k = float(iat_c) + 273.15
    if ect_c is not None:
        blend = _unit_interval(c_blend, "c_blend")
        t_ect_k = float(ect_c) + 273.15
        t_charge_k = t_iat_k + blend * (t_ect_k - t_iat_k)
    else:
        t_charge_k = t_iat_k
    if t_charge_k <= 0.0:
        raise ValueError("Charge temperature must be > 0 K")

    v_cyl_m3 = (v_disp / 1000.0) / n_cyl
    m_air_mg = ((p_map_pa * v_cyl_m3 * ve_val) / (R_AIR * t_charge_k)) * 1e6
    m_air_ref_mg = RHO_AIR_0_G_L * (v_disp / n_cyl) * 1000.0
    results: dict[str, Any] = {
        "mode": "speed_density",
        "t_charge_c": round(t_charge_k - 273.15, 2),
        "t_charge_k": round(t_charge_k, 2),
        "air_mass_mg_stroke": round(m_air_mg, 2),
        "load_g_rev": round((m_air_mg / 1000.0) * (n_cyl / 2.0), 4),
        "rel_load_rl_pct": round((m_air_mg / m_air_ref_mg) * 100.0, 2),
    }
    if rpm is not None:
        rpm_v = _pos(rpm, "rpm")
        results["maf_g_s"] = round((m_air_mg / 1000.0) * rpm_v * n_cyl / 120.0, 2)
    return results


def _calc_air_mass_maf(
    n_cyl: int,
    maf_g_s: float,
    rpm: float,
    disp_l: float | None,
) -> dict[str, Any]:
    maf_v = _pos(maf_g_s, "maf_g_s")
    rpm_v = _pos(rpm, "rpm")
    m_air_mg = ((maf_v * 120.0) / (rpm_v * n_cyl)) * 1000.0
    results: dict[str, Any] = {
        "mode": "maf",
        "maf_g_s": round(maf_v, 2),
        "air_mass_mg_stroke": round(m_air_mg, 2),
        "load_g_rev": round((maf_v * 60.0) / rpm_v, 4),
    }
    if disp_l is not None:
        v_disp = _pos(disp_l, "disp_l")
        m_air_ref_mg = RHO_AIR_0_G_L * (v_disp / n_cyl) * 1000.0
        results["rel_load_rl_pct"] = round((m_air_mg / m_air_ref_mg) * 100.0, 2)
    return results


def calc_air_mass(  # noqa: PLR0913, PLR0917
    cylinders: int,
    disp_l: float | None = None,
    map_kpa: float | None = None,
    ve: float = 0.9,
    iat_c: float = 30.0,
    ect_c: float | None = None,
    c_blend: float = 0.0,
    maf_g_s: float | None = None,
    rpm: float | None = None,
    afr_stoich: float = 14.7,
    lambda_target: float = 1.0,
) -> dict[str, Any]:
    """4-stroke cylinder air mass, MAF, g/rev load, Bosch rl%, and target fuel mass."""
    n_cyl = int(_pos(cylinders, "cylinders"))
    afr = _pos(afr_stoich, "afr_stoich")
    lam = _pos(lambda_target, "lambda_target")

    sd_mode = disp_l is not None and map_kpa is not None
    if disp_l is not None and map_kpa is not None:
        results = _calc_air_mass_sd(
            n_cyl,
            disp_l,
            map_kpa,
            ve=ve,
            iat_c=iat_c,
            ect_c=ect_c,
            c_blend=c_blend,
            rpm=rpm,
        )
    elif maf_g_s is not None and rpm is not None:
        results = _calc_air_mass_maf(n_cyl, maf_g_s, rpm, disp_l)
    else:
        raise ValueError(
            "Provide either (disp_l and map_kpa) for Speed Density "
            "or (maf_g_s and rpm) for MAF mode."
        )

    m_fuel_mg = results["air_mass_mg_stroke"] / (afr * lam)
    results["fuel_mass_mg_stroke"] = round(m_fuel_mg, 3)
    if "maf_g_s" in results:
        results["fuel_flow_total_g_s"] = round(results["maf_g_s"] / (afr * lam), 3)

    return {
        "calculator": "air_mass",
        "topic_refs": ["speed_density_ve_model", "maf_alpha_n_hybrid_load"],
        "inputs": {
            "cylinders": n_cyl,
            "disp_l": disp_l,
            "map_kpa": map_kpa,
            "ve": ve if sd_mode else None,
            "iat_c": iat_c if sd_mode else None,
            "ect_c": ect_c,
            "c_blend": c_blend if ect_c is not None else None,
            "maf_g_s": maf_g_s,
            "rpm": rpm,
            "afr_stoich": afr,
            "lambda_target": lam,
        },
        "results": results,
    }
