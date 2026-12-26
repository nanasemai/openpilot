import unittest
from types import SimpleNamespace

from opendbc.car import CanData, gen_empty_fingerprint, structs
from opendbc.car.gm.carcontroller import CarController
from opendbc.car.gm.handoff import GmCamIntHandoff, MAX_LOOPBACK_AGE_NS, MIN_STOCK_FRAME_AGE_NS
from opendbc.car.gm.interface import CarInterface
from opendbc.car.gm.values import (
  CAM_INT_SOFT_LIMIT_CAR, CAMERA_INT_CAR, CAR, CarControllerParams, GMSafetyFlags,
  get_gm_cam_int_next_counter, get_gm_cam_int_steer_step, get_gm_steer_threshold,
  is_gm_cam_int_control_active,
)


def make_cs(now_ns: int):
  cs = SimpleNamespace()
  cs.out = SimpleNamespace(
    canValid=True,
    steeringAngleDeg=0.0,
    steeringTorque=0.0,
    steeringRateDeg=0.0,
    steeringPressed=False,
    gearShifter=structs.CarState.GearShifter.drive,
    steerFaultTemporary=False,
    steerFaultPermanent=False,
    standstill=False,
    vEgo=20.0,
  )
  cs.engine_rpm = 800.0
  cs.system_power_mode = 2
  cs.pt_lka_steering_cmd_counter = 0
  cs.pt_lka_steering_cmd_ts_nanos = 0
  cs.pt_lka_steering_cmd_frames = 0
  cs.loopback_lka_steering_cmd_updated = False
  cs.loopback_lka_steering_cmd_counter = 0
  cs.loopback_lka_steering_cmd_ts_nanos = 0
  cs.buttons_counter = 0
  cs.pscm_status = {key: 0 for key in (
    "HandsOffSWDetectionMode",
    "HandsOffSWlDetectionStatus",
    "LKATorqueDeliveredStatus",
    "LKADriverAppldTrq",
    "LKATorqueDelivered",
    "LKATotalTorqueDelivered",
    "RollingCounter",
    "PSCMStatusChecksum",
  )}
  return cs


def make_cc():
  cc = structs.CarControl()
  cc.latActive = True
  cc.actuators.torque = 0.5
  return cc.as_reader()


def decode_steering(msg):
  dat = msg[1]
  return {
    "RollingCounter": (dat[0] >> 4) & 0x3,
    "LKASSteeringCmdActive": (dat[0] >> 3) & 0x1,
  }


class TestGmCamIntHandoff(unittest.TestCase):
  def test_waits_for_two_fresh_stock_frames(self):
    handoff = GmCamIntHandoff()
    now = 10_000_000_000
    self.assertIsNone(handoff.can_takeover(0, 0, 0, now))
    self.assertIsNone(handoff.can_takeover(1, now - 100_000_000, 0, now))
    self.assertIsNone(handoff.can_takeover(2, now - MIN_STOCK_FRAME_AGE_NS, 0, now))
    self.assertEqual(handoff.can_takeover(2, now - 50_000_000, 2, now), 3)

  def test_requires_two_idle_loopbacks(self):
    handoff = GmCamIntHandoff()
    now = 1_000_000_000
    self.assertTrue(handoff.begin_idle(3, now))
    self.assertFalse(handoff.active_allowed())
    self.assertTrue(handoff.on_loopback(3, now + 2_000_000))
    self.assertFalse(handoff.active_allowed())
    self.assertTrue(handoff.on_idle_sent(0, now + 100_000_000))
    self.assertTrue(handoff.on_loopback(0, now + 102_000_000))
    self.assertTrue(handoff.active_allowed())

  def test_stale_loopback_requires_reconfirmation(self):
    handoff = GmCamIntHandoff()
    handoff.begin_idle(1, 1_000_000_000)
    handoff.on_loopback(1, 1_010_000_000)
    handoff.on_idle_sent(2, 1_100_000_000)
    handoff.on_loopback(2, 1_110_000_000)
    stale_now = 1_110_000_000 + MAX_LOOPBACK_AGE_NS + 1
    self.assertTrue(handoff.refresh_loopback(stale_now, 1_110_000_000))
    self.assertFalse(handoff.active_allowed())


class TestGmCamIntHelpers(unittest.TestCase):
  def test_counter_only_advances_on_monotonic_loopback(self):
    self.assertEqual(get_gm_cam_int_next_counter(0, None, False, 0), (0, None))
    self.assertEqual(get_gm_cam_int_next_counter(0, None, True, 0), (1, 0))
    self.assertEqual(get_gm_cam_int_next_counter(2, 1, True, 3), (0, 3))
    self.assertEqual(get_gm_cam_int_next_counter(1, 0, True, 0), (1, 0))
    self.assertEqual(get_gm_cam_int_next_counter(2, 1, True, 0), (2, 1))

  def test_safe_off_keeps_active_cadence_for_one_frame(self):
    self.assertEqual(get_gm_cam_int_steer_step(True, False, 3, 10), 3)
    self.assertEqual(get_gm_cam_int_steer_step(False, True, 3, 10), 3)
    self.assertEqual(get_gm_cam_int_steer_step(False, False, 3, 10), 10)

  def test_ats_profile_and_safety_limits(self):
    self.assertIn(CAR.CADILLAC_ATS, CAMERA_INT_CAR)
    self.assertEqual(CAM_INT_SOFT_LIMIT_CAR, {CAR.CADILLAC_ATS})
    self.assertEqual(get_gm_steer_threshold(CAR.CADILLAC_ATS), 1.5)
    self.assertEqual(get_gm_steer_threshold(CAR.CHEVROLET_VOLT), 1.0)

    params = CarControllerParams(SimpleNamespace(carFingerprint=CAR.CADILLAC_ATS))
    self.assertEqual((params.STEER_DRIVER_ALLOWANCE, params.STEER_DRIVER_MULTIPLIER), (150, 3))
    ct5 = CarControllerParams(SimpleNamespace(carFingerprint=CAR.CADILLAC_CT5))
    self.assertEqual((ct5.STEER_DRIVER_ALLOWANCE, ct5.STEER_DRIVER_MULTIPLIER), (65, 4))
    official = CarControllerParams(SimpleNamespace(carFingerprint=CAR.CHEVROLET_VOLT))
    self.assertEqual((official.STEER_DRIVER_ALLOWANCE, official.STEER_DRIVER_MULTIPLIER), (65, 4))

  def test_power_gear_and_can_gate(self):
    drive = structs.CarState.GearShifter.drive
    park = structs.CarState.GearShifter.park
    self.assertTrue(is_gm_cam_int_control_active(CAR.CADILLAC_ATS, True, True, drive, 2))
    self.assertFalse(is_gm_cam_int_control_active(CAR.CADILLAC_ATS, True, True, park, 2))
    self.assertFalse(is_gm_cam_int_control_active(CAR.CADILLAC_ATS, True, False, drive, 2))
    self.assertFalse(is_gm_cam_int_control_active(CAR.CADILLAC_ATS, True, True, drive, 1))
    self.assertFalse(is_gm_cam_int_control_active(CAR.CADILLAC_ATS, True, True, drive, 2, False))


class TestAtsInterface(unittest.TestCase):
  def test_ats_uses_stock_longitudinal_cam_int(self):
    CP = CarInterface.get_params(CAR.CADILLAC_ATS, gen_empty_fingerprint(), [], False, False, False)
    self.assertEqual(CP.networkLocation, structs.CarParams.NetworkLocation.fwdCamera)
    self.assertFalse(CP.radarUnavailable)
    self.assertFalse(CP.alphaLongitudinalAvailable)
    self.assertTrue(CP.pcmCruise)
    self.assertFalse(CP.openpilotLongitudinalControl)
    self.assertEqual(CP.safetyConfigs[0].safetyParam,
                     GMSafetyFlags.HW_CAM_INT | GMSafetyFlags.HW_CAM_INT_SOFT)
    self.assertAlmostEqual(CP.steerActuatorDelay, 0.2, places=5)
    self.assertEqual(CP.lateralTuning.which(), "torque")

  def test_alpha_long_does_not_enable_ats_longitudinal(self):
    CP = CarInterface.get_params(CAR.CADILLAC_ATS, gen_empty_fingerprint(), [], True, False, False)
    self.assertFalse(CP.alphaLongitudinalAvailable)
    self.assertTrue(CP.pcmCruise)
    self.assertFalse(CP.openpilotLongitudinalControl)
    self.assertFalse(CP.safetyConfigs[0].safetyParam & GMSafetyFlags.HW_CAM_INT_LONG)


class TestAtsControllerHandoff(unittest.TestCase):
  def setUp(self):
    fp = gen_empty_fingerprint()
    cp = CarInterface.get_params(CAR.CADILLAC_ATS, fp, [], False, False, False)
    cp_sp = CarInterface.get_params_sp(cp, CAR.CADILLAC_ATS, fp, [], False, False, False)
    self.controller = CarController({}, cp, cp_sp)

  @staticmethod
  def _steering_msgs(can_sends):
    return [CanData(*m) for m in can_sends if m[0] == 0x180]

  def test_two_idle_frames_must_loop_before_active(self):
    now = 10_000_000_000
    cs = make_cs(now)
    cs.pt_lka_steering_cmd_frames = 2
    cs.pt_lka_steering_cmd_counter = 2
    cs.pt_lka_steering_cmd_ts_nanos = now - 50_000_000

    self.controller.frame = 10
    _, sends = self.controller.update(make_cc(), None, cs, now)
    first = self._steering_msgs(sends)
    self.assertEqual(len(first), 1)
    first_data = decode_steering(first[0])
    self.assertEqual(first_data["RollingCounter"], 3)
    self.assertEqual(first_data["LKASSteeringCmdActive"], 0)

    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 3
    cs.loopback_lka_steering_cmd_ts_nanos = now + 2_000_000
    self.controller.frame = 20
    _, sends = self.controller.update(make_cc(), None, cs, now + 50_000_000)
    second = self._steering_msgs(sends)
    self.assertEqual(len(second), 1)
    second_data = decode_steering(second[0])
    self.assertEqual(second_data["RollingCounter"], 0)
    self.assertEqual(second_data["LKASSteeringCmdActive"], 0)

    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 0
    cs.loopback_lka_steering_cmd_ts_nanos = now + 52_000_000
    self.controller.frame = 30
    _, sends = self.controller.update(make_cc(), None, cs, now + 100_000_000)
    third = self._steering_msgs(sends)
    self.assertEqual(len(third), 1)
    third_data = decode_steering(third[0])
    self.assertEqual(third_data["RollingCounter"], 1)
    self.assertEqual(third_data["LKASSteeringCmdActive"], 1)

  def test_no_stock_frames_suppresses_lkas(self):
    now = 10_000_000_000
    cs = make_cs(now)
    self.controller.frame = 10
    _, sends = self.controller.update(make_cc(), None, cs, now)
    self.assertEqual(self._steering_msgs(sends), [])

  def test_unconfirmed_attempt_follows_live_stock_counter(self):
    now = 10_000_000_000
    cs = make_cs(now)
    cs.pt_lka_steering_cmd_frames = 2
    cs.pt_lka_steering_cmd_counter = 1
    cs.pt_lka_steering_cmd_ts_nanos = now - 50_000_000

    self.controller.frame = 10
    _, sends = self.controller.update(make_cc(), None, cs, now)
    first_data = decode_steering(self._steering_msgs(sends)[0])
    self.assertEqual(first_data["RollingCounter"], 2)

    cs.pt_lka_steering_cmd_counter = 0
    cs.pt_lka_steering_cmd_ts_nanos = now + 100_000_000
    cs.loopback_lka_steering_cmd_updated = False
    self.controller.frame = 20
    _, sends = self.controller.update(make_cc(), None, cs, now + 150_000_000)
    second_data = decode_steering(self._steering_msgs(sends)[0])
    self.assertEqual(second_data, {"RollingCounter": 1, "LKASSteeringCmdActive": 0})

  def test_stale_loopback_releases_active_request(self):
    now = 10_000_000_000
    cs = make_cs(now)
    cs.pt_lka_steering_cmd_frames = 2
    cs.pt_lka_steering_cmd_counter = 2
    cs.pt_lka_steering_cmd_ts_nanos = now - 50_000_000
    self.controller.frame = 10
    self.controller.update(make_cc(), None, cs, now)
    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 3
    cs.loopback_lka_steering_cmd_ts_nanos = now + 2_000_000
    self.controller.frame = 20
    self.controller.update(make_cc(), None, cs, now + 50_000_000)
    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 0
    cs.loopback_lka_steering_cmd_ts_nanos = now + 52_000_000
    self.controller.frame = 30
    self.controller.update(make_cc(), None, cs, now + 100_000_000)

    cs.loopback_lka_steering_cmd_updated = False
    self.controller.frame = 80
    _, sends = self.controller.update(make_cc(), None, cs, now + 700_000_000)
    stale_data = decode_steering(self._steering_msgs(sends)[0])
    self.assertEqual(stale_data["LKASSteeringCmdActive"], 0)

  def test_park_releases_active_request(self):
    now = 10_000_000_000
    cs = make_cs(now)
    cs.pt_lka_steering_cmd_frames = 2
    cs.pt_lka_steering_cmd_counter = 2
    cs.pt_lka_steering_cmd_ts_nanos = now - 50_000_000
    self.controller.frame = 10
    self.controller.update(make_cc(), None, cs, now)
    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 3
    cs.loopback_lka_steering_cmd_ts_nanos = now + 2_000_000
    self.controller.frame = 20
    self.controller.update(make_cc(), None, cs, now + 50_000_000)
    cs.loopback_lka_steering_cmd_updated = True
    cs.loopback_lka_steering_cmd_counter = 0
    cs.loopback_lka_steering_cmd_ts_nanos = now + 52_000_000
    cs.out.gearShifter = structs.CarState.GearShifter.park
    self.controller.frame = 30
    _, sends = self.controller.update(make_cc(), None, cs, now + 100_000_000)
    parking = self._steering_msgs(sends)
    self.assertEqual(len(parking), 1)
    data = decode_steering(parking[0])
    self.assertEqual(data["LKASSteeringCmdActive"], 0)


if __name__ == "__main__":
  unittest.main()
