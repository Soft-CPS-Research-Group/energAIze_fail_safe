"""Conservative per-phase active power inside an apparent power or RMS current rating."""
from decimal import Decimal
from fractions import Fraction
from math import isqrt


def magnitude(value, name, *, positive=False):
    if type(value) not in (int, float) or not 0 <= value <= 10**12 or (positive and value == 0):
        raise ValueError(f"Invalid phase envelope quantity {name}")
    return Fraction(str(value))


def phase_power_bounds(phase, evidence, active_bounds):
    apparent = phase.get("contracted_power_kva")
    current = phase.get("current_limit_a")
    if apparent is None and current is None:
        return active_bounds
    if not isinstance(evidence, dict) or not isinstance(evidence.get("reference"), str) or not evidence["reference"].strip():
        raise ValueError("Apparent-power limit requires a verified phase envelope; "
                         f"an RMS limit requires a verified current envelope for {phase['phase']}")
    nonactive = magnitude(evidence.get("max_nonactive_kva"), "max_nonactive_kva")
    ratings = []
    if apparent is not None:
        ratings.append(magnitude(apparent, "contracted_power_kva"))
    if current is not None:
        volts = magnitude(evidence.get("min_voltage_v"), "min_voltage_v", positive=True)
        ratings.append(magnitude(current, "current_limit_a") * volts / 1000)
    squared_budget = min(ratings) ** 2 - nonactive ** 2
    if squared_budget < 0:
        raise ValueError(f"Non-active power alone can exceed the rating for {phase['phase']}")
    # For one phase S² = P² + N², where N includes all non-active power, including distortion.
    # Floor to 10⁻⁶ kW (one milliwatt). Integer square root cannot round up.
    scaled = squared_budget * 10**12
    ticks = isqrt(scaled.numerator // scaled.denominator)
    budget = Decimal(ticks).scaleb(-6)
    lower, upper = active_bounds
    lower = -budget if lower is None else max(-budget, Decimal(str(lower)))
    upper = budget if upper is None else min(budget, Decimal(str(upper)))
    return str(lower), str(upper)
