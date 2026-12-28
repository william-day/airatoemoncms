"""Values worked out from what the heatpump reports."""

WATER_HEAT_CAPACITY = 4184  # J per kg per °C
HOLD_SCANS = 10  # keep reporting heat for this many scans after the heatpump stops

# Scans left before the heat output is reported as zero
hold_scans_left = 0


def calculate_heat_output(delta_t, flow_rate):
    """Heat in watts, from a temperature difference in °C and a flow in litres per minute."""
    return delta_t * WATER_HEAT_CAPACITY * flow_rate / 60


def add_calculated_values(aira_state, dhw_target_temp):
    """Returns a copy of the state with a 'calculated_values' section."""
    global hold_scans_left

    check_state = aira_state['system_check_state']
    sensors = check_state['sensor_values']
    megmet = check_state['megmet_status']
    electrical_power = check_state['energy_calculation']['current_electrical_power_w']

    delta_t = sensors['outdoor_unit_supply_temperature'] - sensors['outdoor_unit_return_temperature']
    heat_output = calculate_heat_output(delta_t, sensors['flow_meter_1'])

    # In theory the immersion heater can also do central heating, but that is unlikely
    if check_state['inline_heater_status']['is_active']:
        # Assume that all power goes to the immersion heater while it is on.
        # Emoncms calculates COP with and without immersion.
        immersion_elec = electrical_power
        non_immersion_elec = 0
        heat_output = 0  # this is heat from the heatpump only
    else:
        immersion_elec = 0
        non_immersion_elec = electrical_power

    # If this turns out not to catch every case, flow rate > 0 is an alternative
    running = megmet['requested_state'] or megmet['current_operation_mode'] or immersion_elec
    heating_water = check_state['valve_status']['dhw_heating_cooling_valve'] == 'POSITION_DHW'

    # The pump can run on after the heatpump stops, so carry on for a while to avoid spikes
    if running:
        hold_scans_left = HOLD_SCANS
    else:
        hold_scans_left = max(0, hold_scans_left - 1)
    if not hold_scans_left:
        heat_output = 0

    return {
        **aira_state,
        'calculated_values': {
            'heating_power': heat_output,
            'immersion_elec': immersion_elec,
            'non_immersion_elec': non_immersion_elec,
            'heatpump_dhw': 1 if running and heating_water else 0,
            'heatpump_ch': 1 if running and not heating_water else 0,
            # Reading this from the heatpump needs a different Bluetooth call, so use the configured value
            'dhw_target_temperature': dhw_target_temp,
        },
    }
