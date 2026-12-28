"""Records what the original code (commit 3d5c574) calculated and exported.

Only needed again if the calculations are changed on purpose:
    python tests/make_golden.py > tests/data/golden.json
"""
import json
import logging
import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')


def state(supply=40.5, ret=35.25, flow=18.5, power=1500, heater=False, requested=1, mode=1, valve='POSITION_HEATING'):
    return {'system_check_state': {
        'sensor_values': {'outdoor_unit_supply_temperature': supply, 'outdoor_unit_return_temperature': ret,
                          'flow_meter_1': flow, 'outdoor_unit_ambient_temperature': -2.5,
                          'indoor_unit_dhw_tank_temperature': 48.0},
        'inline_heater_status': {'is_active': heater},
        'energy_calculation': {'current_electrical_power_w': power, 'cop_now': 3.5},
        'megmet_status': {'requested_state': requested, 'current_operation_mode': mode, 'outdoor_unit_defrosting': True},
        'valve_status': {'dhw_heating_cooling_valve': valve},
    }}


def sequence():
    off = dict(requested=0, mode=0, power=20)
    return ([state(), state(valve='POSITION_DHW'), state(heater=True, valve='POSITION_DHW'), state(supply=30.0)]
            + [state(**off) for _ in range(12)] + [state(flow=0), state(heater=True, power=3000, requested=0, mode=0)])


RULES = {
    'heatpump_elec': 'calculated_values/non_immersion_elec', 'heatpump_heat': 'calculated_values/heating_power',
    'heatpump_flowT': 'system_check_state/sensor_values/outdoor_unit_supply_temperature',
    'heatpump_outsideT': 'system_check_state/sensor_values/outdoor_unit_ambient_temperature',
    'heatpump_dhw': 'calculated_values/heatpump_dhw', 'heatpump_ch': 'calculated_values/heatpump_ch',
    'heatpump_dhwTargetT': 'calculated_values/dhw_target_temperature',
    'immersion_elec': 'calculated_values/immersion_elec',
    'defrost': 'system_check_state/megmet_status/outdoor_unit_defrosting',
    'text_is_skipped': 'system_check_state/valve_status/dhw_heating_cooling_valve',
    'missing_is_skipped': 'system_check_state/nothing/here',
}


def outputs(module):
    module.heatpump_hold_running = 0
    enriched = [module.enrich_state(s, 50) for s in sequence()]
    return {'calculated': [e['calculated_values'] for e in enriched],
            'exported': [module.transform_to_emoncms(e, RULES) for e in enriched]}


if __name__ == '__main__':
    import types
    source = subprocess.check_output(['git', 'show', '3d5c574:app/airatoemoncms.py'], cwd=ROOT, text=True)
    logging.basicConfig = lambda **kwargs: None  # the original opened /logs on import
    original = types.ModuleType('original')
    exec(compile(source, 'original', 'exec'), original.__dict__)
    json.dump(outputs(original), sys.stdout, indent=1)
