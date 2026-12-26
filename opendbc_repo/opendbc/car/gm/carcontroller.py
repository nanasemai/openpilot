import numpy as np
from opendbc.can import CANPacker
from opendbc.car import Bus, DT_CTRL, structs
from opendbc.car.carlog import carlog
from opendbc.car.lateral import apply_driver_steer_torque_limits, common_fault_avoidance
from opendbc.car.gm import gmcan
from opendbc.car.gm.handoff import GmCamIntHandoff
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.gm.values import (
  CAM_INT_LATERAL_PROFILES, CAM_INT_SOFT_LIMIT_CAR, DBC, CanBus, CarControllerParams, CruiseButtons,
  get_gm_cam_int_next_counter, get_gm_cam_int_steer_step, is_gm_cam_int_control_active,
  should_wait_for_gm_cam_int_loopback,
)
from opendbc.car.interfaces import CarControllerBase

VisualAlert = structs.CarControl.HUDControl.VisualAlert
NetworkLocation = structs.CarParams.NetworkLocation
LongCtrlState = structs.CarControl.Actuators.LongControlState

# Camera cancels up to 0.1s after brake is pressed, ECM allows 0.5s
CAMERA_CANCEL_DELAY_FRAMES = 10
# Enforce a minimum interval between steering messages to avoid a fault
MIN_STEER_MSG_INTERVAL_MS = 15

# C2 ATS CAM_INT protections
MAX_STEER_RATE = 100  # deg/s
MAX_STEER_RATE_FRAMES = 19
STEER_FAULT_REARM_FRAMES = 150  # ~1.5 s @100Hz


class CarController(CarControllerBase):
  def __init__(self, dbc_names, CP, CP_SP):
    super().__init__(dbc_names, CP, CP_SP)
    self.start_time = 0.
    self.apply_torque_last = 0
    self.apply_gas = 0
    self.apply_brake = 0
    self.last_steer_frame = 0
    self.last_button_frame = 0
    self.cancel_counter = 0

    self.lka_steering_cmd_counter = 0
    self.lka_icon_status_last = (False, False)

    # C2 ATS CAM_INT handoff and protection state
    self.last_confirmed_lka_counter = None
    self.cam_int_waiting_loopback = False
    self.steer_rate_counter = 0
    self.steer_fault_rearm_frames = 0
    self.last_steer_send_ns = 0
    self.steer_send_skipped = 0
    self.last_sent_idx = None
    self._counter_wait_logged = False
    self.last_steer_req = False
    self.cam_int_handoff = GmCamIntHandoff() if self.CP.carFingerprint in CAM_INT_SOFT_LIMIT_CAR else None
    self._abnormal_angle_logged = False
    self._park_logged = False
    self._engine_off_logged = False
    self._power_off_logged = False
    self.driver_override_frames = 0
    self._driver_override_release_logged = False

    self.params = CarControllerParams(self.CP)
    self.cam_int_profile = CAM_INT_LATERAL_PROFILES.get(self.CP.carFingerprint)

    self.packer_pt = CANPacker(DBC[self.CP.carFingerprint][Bus.pt])
    self.packer_obj = CANPacker(DBC[self.CP.carFingerprint][Bus.radar])
    self.packer_ch = CANPacker(DBC[self.CP.carFingerprint][Bus.chassis])

  def update(self, CC, CC_SP, CS, now_nanos):
    actuators = CC.actuators
    hud_control = CC.hudControl
    hud_alert = hud_control.visualAlert
    hud_v_cruise = hud_control.setSpeed
    if hud_v_cruise > 70:
      hud_v_cruise = 0

    # Send CAN commands.
    can_sends = []

    if self.cam_int_handoff is not None:
      can_sends += self._update_ats_cam_int_steering(CC, CS, now_nanos)
    else:
      # Steering (Active: 50Hz, inactive: 10Hz)
      steer_step = self.params.STEER_STEP if CC.latActive else self.params.INACTIVE_STEER_STEP

      if self.CP.networkLocation == NetworkLocation.fwdCamera:
        # Also send at 50Hz:
        # - on startup, first few msgs are blocked
        # - until we're in sync with camera so counters align when relay closes, preventing a fault.
        #   openpilot can subtly drift, so this is activated throughout a drive to stay synced
        out_of_sync = self.lka_steering_cmd_counter % 4 != (CS.cam_lka_steering_cmd_counter + 1) % 4
        if CS.loopback_lka_steering_cmd_ts_nanos == 0 or out_of_sync:
          steer_step = self.params.STEER_STEP

      self.lka_steering_cmd_counter += 1 if CS.loopback_lka_steering_cmd_updated else 0

      # Avoid GM EPS faults when transmitting messages too close together: skip this transmit if we
      # received the ASCMLKASteeringCmd loopback confirmation too recently
      last_lka_steer_msg_ms = (now_nanos - CS.loopback_lka_steering_cmd_ts_nanos) * 1e-6
      if (self.frame - self.last_steer_frame) >= steer_step and last_lka_steer_msg_ms > MIN_STEER_MSG_INTERVAL_MS:
        # Initialize ASCMLKASteeringCmd counter using the camera until we get a msg on the bus
        if CS.loopback_lka_steering_cmd_ts_nanos == 0:
          self.lka_steering_cmd_counter = CS.pt_lka_steering_cmd_counter + 1

        if CC.latActive:
          new_torque = int(round(actuators.torque * self.params.STEER_MAX))
          apply_torque = apply_driver_steer_torque_limits(new_torque, self.apply_torque_last, CS.out.steeringTorque, self.params)
        else:
          apply_torque = 0

        self.last_steer_frame = self.frame
        self.apply_torque_last = apply_torque
        idx = self.lka_steering_cmd_counter % 4
        can_sends.append(gmcan.create_steering_control(self.packer_pt, CanBus.POWERTRAIN, apply_torque, idx, CC.latActive))

    if self.CP.openpilotLongitudinalControl:
      # Gas/regen, brakes, and UI commands - all at 25Hz
      if self.frame % 4 == 0:
        stopping = actuators.longControlState == LongCtrlState.stopping
        if not CC.longActive:
          # ASCM sends max regen when not enabled
          self.apply_gas = self.params.INACTIVE_REGEN
          self.apply_brake = 0
        else:
          self.apply_gas = float(np.interp(actuators.accel, self.params.GAS_LOOKUP_BP, self.params.GAS_LOOKUP_V))
          self.apply_brake = int(round(np.interp(actuators.accel, self.params.BRAKE_LOOKUP_BP, self.params.BRAKE_LOOKUP_V)))
          # Don't allow any gas above inactive regen while stopping
          # FIXME: brakes aren't applied immediately when enabling at a stop
          if stopping:
            self.apply_gas = self.params.INACTIVE_REGEN

        idx = (self.frame // 4) % 4

        at_full_stop = CC.longActive and CS.out.standstill
        near_stop = CC.longActive and (abs(CS.out.vEgo) < self.params.NEAR_STOP_BRAKE_PHASE)
        friction_brake_bus = CanBus.CHASSIS
        # GM Camera exceptions
        # TODO: can we always check the longControlState?
        if self.CP.networkLocation == NetworkLocation.fwdCamera:
          at_full_stop = at_full_stop and stopping
          friction_brake_bus = CanBus.POWERTRAIN

        # GasRegenCmdActive needs to be 1 to avoid cruise faults. It describes the ACC state, not actuation
        can_sends.append(gmcan.create_gas_regen_command(self.packer_pt, CanBus.POWERTRAIN, self.apply_gas, idx, CC.enabled, at_full_stop))
        can_sends.append(gmcan.create_friction_brake_command(self.packer_ch, friction_brake_bus, self.apply_brake,
                                                             idx, CC.enabled, near_stop, at_full_stop, self.CP))

        # Send dashboard UI commands (ACC status)
        send_fcw = hud_alert == VisualAlert.fcw
        can_sends.append(gmcan.create_acc_dashboard_command(self.packer_pt, CanBus.POWERTRAIN, CC.enabled,
                                                            hud_v_cruise * CV.MS_TO_KPH, hud_control, send_fcw))

      # Radar needs to know current speed and yaw rate (50hz),
      # and that ADAS is alive (10hz)
      if not self.CP.radarUnavailable:
        tt = self.frame * DT_CTRL
        time_and_headlights_step = 10
        if self.frame % time_and_headlights_step == 0:
          idx = (self.frame // time_and_headlights_step) % 4
          can_sends.append(gmcan.create_adas_time_status(CanBus.OBSTACLE, int((tt - self.start_time) * 60), idx))
          can_sends.append(gmcan.create_adas_headlights_status(self.packer_obj, CanBus.OBSTACLE))

        speed_and_accelerometer_step = 2
        if self.frame % speed_and_accelerometer_step == 0:
          idx = (self.frame // speed_and_accelerometer_step) % 4
          can_sends.append(gmcan.create_adas_steering_status(CanBus.OBSTACLE, idx))
          can_sends.append(gmcan.create_adas_accelerometer_speed_status(CanBus.OBSTACLE, abs(CS.out.vEgo), idx))

      if self.CP.networkLocation == NetworkLocation.gateway and self.frame % self.params.ADAS_KEEPALIVE_STEP == 0:
        can_sends += gmcan.create_adas_keepalive(CanBus.POWERTRAIN)

    else:
      # While car is braking, cancel button causes ECM to enter a soft disable state with a fault status.
      # A delayed cancellation allows camera to cancel and avoids a fault when user depresses brake quickly
      self.cancel_counter = self.cancel_counter + 1 if CC.cruiseControl.cancel else 0

      # Stock longitudinal, integrated at camera
      if (self.frame - self.last_button_frame) * DT_CTRL > 0.04:
        if self.cancel_counter > CAMERA_CANCEL_DELAY_FRAMES:
          self.last_button_frame = self.frame
          can_sends.append(gmcan.create_buttons(self.packer_pt, CanBus.CAMERA, CS.buttons_counter, CruiseButtons.CANCEL))

    if self.CP.networkLocation == NetworkLocation.fwdCamera:
      # Silence "Take Steering" alert sent by camera, forward PSCMStatus with HandsOffSWlDetectionStatus=1
      if self.frame % 10 == 0:
        can_sends.append(gmcan.create_pscm_status(self.packer_pt, CanBus.CAMERA, CS.pscm_status))

    new_actuators = actuators.as_builder()
    new_actuators.torque = self.apply_torque_last / self.params.STEER_MAX
    new_actuators.torqueOutputCan = self.apply_torque_last
    new_actuators.gas = self.apply_gas
    new_actuators.brake = self.apply_brake

    self.frame += 1
    return new_actuators, can_sends

  def _update_ats_cam_int_steering(self, CC, CS, now_nanos):
    """C2 ATS CAM_INT steering, handoff and EPS-fault protection."""
    can_sends = []

    cam_int_controls_active = is_gm_cam_int_control_active(
      self.CP.carFingerprint, CC.latActive, CS.engine_rpm > 0, CS.out.gearShifter,
      CS.system_power_mode, can_valid=CS.out.canValid)

    handoff_send_allowed = True
    handoff_next_counter = None
    previous_confirmed = self.last_confirmed_lka_counter
    self.lka_steering_cmd_counter, self.last_confirmed_lka_counter = get_gm_cam_int_next_counter(
      self.lka_steering_cmd_counter, self.last_confirmed_lka_counter,
      CS.loopback_lka_steering_cmd_updated, CS.loopback_lka_steering_cmd_counter)
    if self.last_confirmed_lka_counter != previous_confirmed:
      self.cam_int_waiting_loopback = False
      if (self.cam_int_handoff.on_loopback(self.last_confirmed_lka_counter, int(CS.loopback_lka_steering_cmd_ts_nanos)) and
          self.cam_int_handoff.active_allowed()):
        carlog.info("GM: LKAS idle handoff confirmed")

    if self.cam_int_handoff.refresh_loopback(now_nanos, int(CS.loopback_lka_steering_cmd_ts_nanos)):
      carlog.info("GM: LKAS loopback stale, disabling lateral control until idle handoff reconfirms")

    if not self.cam_int_handoff.active_allowed():
      cam_int_controls_active = False
      if self.cam_int_handoff.state == self.cam_int_handoff.WAIT_STOCK:
        handoff_next_counter = self.cam_int_handoff.can_takeover(
          int(CS.pt_lka_steering_cmd_frames), int(CS.pt_lka_steering_cmd_ts_nanos),
          int(CS.pt_lka_steering_cmd_counter), now_nanos)
        if handoff_next_counter is None:
          handoff_send_allowed = False
      elif self.last_confirmed_lka_counter is None:
        handoff_next_counter = self.cam_int_handoff.refresh_unconfirmed_counter(
          int(CS.pt_lka_steering_cmd_ts_nanos), int(CS.pt_lka_steering_cmd_counter), now_nanos)

    profile = self.cam_int_profile
    abnormal_angle = False
    driver_override_condition = False
    if profile is not None:
      abnormal_angle = abs(CS.out.steeringAngleDeg) > profile.abnormal_angle_deg
      if abnormal_angle:
        cam_int_controls_active = False
      driver_override_condition = (
        cam_int_controls_active and
        abs(CS.out.steeringTorque) > profile.driver_override_release_torque_nm and
        abs(CS.out.steeringAngleDeg) > profile.driver_override_release_deg
      )
      if driver_override_condition and self.driver_override_frames >= profile.driver_override_release_frames:
        cam_int_controls_active = False

      if abnormal_angle:
        if CC.latActive and not self._abnormal_angle_logged:
          carlog.info(f"GM: Abnormal steering angle: {CS.out.steeringAngleDeg:.1f}°, disabling lateral control")
          self._abnormal_angle_logged = True
      else:
        self._abnormal_angle_logged = False

      if CS.out.steerFaultTemporary or self.steer_fault_rearm_frames > 0:
        cam_int_controls_active = False

    steer_step = get_gm_cam_int_steer_step(
      cam_int_controls_active, self.last_steer_req, self.params.STEER_STEP, self.params.INACTIVE_STEER_STEP)

    if CS.system_power_mode not in (2, 3):
      if not self._power_off_logged:
        carlog.info(f"GM: SystemPowerMode={CS.system_power_mode}, disabling LKAS")
        self._power_off_logged = True
    else:
      self._power_off_logged = False

    since_last_send_ms = (now_nanos - self.last_steer_send_ns) * 1e-6
    min_msg_interval_ok = self.last_steer_send_ns == 0 or since_last_send_ms > MIN_STEER_MSG_INTERVAL_MS
    min_msg_interval_ok = min_msg_interval_ok and not should_wait_for_gm_cam_int_loopback(
      self.cam_int_waiting_loopback, None if self.last_steer_send_ns == 0 else since_last_send_ms)
    if self.last_steer_send_ns == 0 and CS.loopback_lka_steering_cmd_ts_nanos == 0 and CS.pt_lka_steering_cmd_ts_nanos > 0:
      last_pt_lka_steer_msg_ms = (now_nanos - CS.pt_lka_steering_cmd_ts_nanos) * 1e-6
      min_msg_interval_ok = min_msg_interval_ok and (last_pt_lka_steer_msg_ms > MIN_STEER_MSG_INTERVAL_MS)
    if not min_msg_interval_ok and (self.frame - self.last_steer_frame) >= steer_step:
      self.steer_send_skipped += 1

    if CS.out.steerFaultTemporary:
      if self.steer_fault_rearm_frames != STEER_FAULT_REARM_FRAMES:
        carlog.info("GM: EPS Temp. Limited, releasing LKAS request for re-arm")
      self.steer_fault_rearm_frames = STEER_FAULT_REARM_FRAMES
    elif self.steer_fault_rearm_frames > 0:
      self.steer_fault_rearm_frames -= 1

    if not (handoff_send_allowed and (self.frame - self.last_steer_frame) >= steer_step and min_msg_interval_ok):
      return can_sends

    if self.cam_int_handoff.state == self.cam_int_handoff.WAIT_STOCK:
      assert handoff_next_counter is not None
      self.lka_steering_cmd_counter = handoff_next_counter
    elif handoff_next_counter is not None:
      self.lka_steering_cmd_counter = handoff_next_counter

    lat_active = cam_int_controls_active
    if not self.cam_int_handoff.active_allowed():
      lat_active = False

    driver_torque = CS.out.steeringTorque
    if lat_active:
      new_torque = int(round(CC.actuators.torque * self.params.STEER_MAX))
      apply_torque = apply_driver_steer_torque_limits(new_torque, self.apply_torque_last, driver_torque, self.params)
    else:
      apply_torque = 0

    if profile is not None:
      if abnormal_angle:
        lat_active = False
        apply_torque = 0

      if driver_override_condition:
        self.driver_override_frames = min(self.driver_override_frames + 1, profile.driver_override_release_frames)
      else:
        self.driver_override_frames = 0
      if self.driver_override_frames >= profile.driver_override_release_frames:
        if not self._driver_override_release_logged:
          carlog.info(f"GM: driver override release LKAS, angle={CS.out.steeringAngleDeg:.1f}°, driver torque={CS.out.steeringTorque:.2f}Nm")
          self._driver_override_release_logged = True
        lat_active = False
        apply_torque = 0
      else:
        self._driver_override_release_logged = False

      driver_override = (CS.out.steeringPressed or
                        (abs(CS.out.steeringRateDeg) >= MAX_STEER_RATE and abs(apply_torque - self.apply_torque_last) <= 10))
      steer_rate_above_limit = abs(CS.out.steeringRateDeg) >= MAX_STEER_RATE and not driver_override
      self.steer_rate_counter, apply_torque_req = common_fault_avoidance(
        steer_rate_above_limit, lat_active, self.steer_rate_counter, MAX_STEER_RATE_FRAMES)
    else:
      apply_torque_req = lat_active

    if self.steer_fault_rearm_frames > 0:
      apply_torque_req = False
      apply_torque = 0

    parked = CS.out.gearShifter == structs.CarState.GearShifter.park
    engine_running = CS.engine_rpm > 0
    if parked:
      if not self._park_logged:
        carlog.info("GM: Park gear detected, disabling LKAS")
        self._park_logged = True
    else:
      self._park_logged = False

    if not engine_running:
      if not self._engine_off_logged:
        carlog.info(f"GM: Engine not running (RPM={CS.engine_rpm:.0f}), disabling LKAS")
        self._engine_off_logged = True
    else:
      self._engine_off_logged = False

    if parked or not engine_running:
      apply_torque_req = False
      apply_torque = 0

    if not self.cam_int_handoff.active_allowed():
      apply_torque_req = False
      apply_torque = 0

    if not apply_torque_req:
      apply_torque = 0

    self.last_steer_frame = self.frame
    self.last_steer_send_ns = now_nanos
    self.cam_int_waiting_loopback = True
    self.apply_torque_last = apply_torque
    self.last_steer_req = bool(apply_torque_req)
    idx = self.lka_steering_cmd_counter % 4
    if self.cam_int_handoff.state == self.cam_int_handoff.WAIT_STOCK:
      if not self.cam_int_handoff.begin_idle(idx, now_nanos):
        raise RuntimeError("GM LKAS handoff state changed unexpectedly")
    elif self.cam_int_handoff.state == self.cam_int_handoff.CONFIRM_IDLE:
      self.cam_int_handoff.on_idle_sent(idx, now_nanos)

    if CS.loopback_lka_steering_cmd_ts_nanos > 0 and self.last_sent_idx is not None:
      if idx == self.last_sent_idx:
        if not self._counter_wait_logged:
          carlog.info(f"GM: waiting for LKAS loopback, resending counter {idx}")
          self._counter_wait_logged = True
      elif idx != (self.last_sent_idx + 1) % 4:
        carlog.info(f"GM: LKAS counter gap {self.last_sent_idx} -> {idx}, skipped {self.steer_send_skipped} sends")
        self._counter_wait_logged = False
      else:
        self._counter_wait_logged = False
    self.last_sent_idx = idx

    can_sends.append(gmcan.create_steering_control(self.packer_pt, CanBus.POWERTRAIN, apply_torque, idx, apply_torque_req))
    return can_sends
