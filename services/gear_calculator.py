"""
Gear size calculator for Kitesurfing, Wingfoiling, and Windsurfing.
Calculates optimal sail / kite / wing size based on rider weight and wind speed.
"""

from typing import Dict, Any, Optional

def calculate_gear_sizes(wind_ms: float, weight_kg: float = 80.0) -> Dict[str, Any]:
    """
    Given wind speed in m/s and rider weight in kg,
    recommends optimal gear sizes.
    """
    if wind_ms < 3.0:
        return {
            "status": "calm",
            "message": "Ветра слишком мало для катания (штиль)",
            "recommendations": {}
        }
    if wind_ms > 25.0:
        return {
            "status": "extreme",
            "message": "Экстремальный штормовой ветер! Катание опасно для жизни",
            "recommendations": {}
        }

    # Wind in knots (1 m/s = 1.94384 knots)
    knots = wind_ms * 1.944
    # Weight scale factor relative to 75 kg baseline
    w_factor = weight_kg / 75.0

    # 1. Wingfoil (standard foil ~1500-1800 cm2 for mid weight)
    # At 15 kts (7.7 m/s), 75kg rider uses ~5.0m
    # Wing size ~ (15 / knots) * 5.0 * (weight / 75)^0.6
    wing_raw = (75.0 / knots) * (w_factor ** 0.6)
    wing_size = max(2.5, min(7.5, round(wing_raw, 1)))

    # 2. Kite Twintip (standard freeride twintip)
    # At 16 kts (8.2 m/s), 75kg rider uses 12m
    # Kite size ~ (190 / knots) * (w_factor ** 0.7)
    kite_tt_raw = (195.0 / knots) * (w_factor ** 0.7)
    kite_tt_size = max(5.0, min(17.0, round(kite_tt_raw, 1)))

    # 3. Kite Hydrofoil (small tube or foil kite)
    # Uses ~ 60% of twintip size
    kite_foil_raw = kite_tt_raw * 0.62
    kite_foil_size = max(3.0, min(13.0, round(kite_foil_raw, 1)))

    # 4. Windsurf Freeride Sail
    # Windsurf sail ~ (115 / knots) * (w_factor ** 0.65)
    ws_sail_raw = (120.0 / knots) * (w_factor ** 0.65)
    ws_sail_size = max(3.7, min(9.5, round(ws_sail_raw, 1)))

    return {
        "status": "ok",
        "wind_ms": round(wind_ms, 1),
        "wind_knots": round(knots, 1),
        "rider_weight_kg": weight_kg,
        "recommendations": {
            "wingfoil": {
                "name": "Вингфойл (крыло)",
                "size": f"{wing_size} м²",
                "ideal_foil": "1200–1600 см²" if knots > 15 else "1700–2100 см²",
                "note": "Для стандартного гидрофойла средней площади"
            },
            "kite_twintip": {
                "name": "Кайт (твинтип / фрирайд)",
                "size": f"{kite_tt_size} м²",
                "note": "Стандартный надувной кайт"
            },
            "kite_foil": {
                "name": "Кайт (гидрофойл)",
                "size": f"{kite_foil_size} м²",
                "note": "Кайт для катания на подводном крыле"
            },
            "windsurf": {
                "name": "Виндсёрфинг (парус)",
                "size": f"{ws_sail_size} м²",
                "note": "Фрирайд-парус"
            }
        }
    }
