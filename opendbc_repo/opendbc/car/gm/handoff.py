from __future__ import annotations

from enum import IntEnum

REQUIRED_STOCK_COUNTER_FRAMES = 2
REQUIRED_IDLE_CONFIRMATIONS = 2
MIN_STOCK_FRAME_AGE_NS = 15_000_000
MAX_STOCK_FRAME_AGE_NS = 250_000_000
MAX_LOOPBACK_AGE_NS = 500_000_000


class GmCamIntHandoffState(IntEnum):
  WAIT_STOCK = 0
  CONFIRM_IDLE = 1
  READY = 2


class GmCamIntHandoff:
  """Track the stock-camera-to-openpilot handoff for GM 0x180 frames."""

  WAIT_STOCK = GmCamIntHandoffState.WAIT_STOCK
  CONFIRM_IDLE = GmCamIntHandoffState.CONFIRM_IDLE
  READY = GmCamIntHandoffState.READY

  def __init__(self):
    self.state = self.WAIT_STOCK
    self.idle_confirmations = 0
    self.expected_counter: int | None = None
    self.expected_sent_ns = 0

  def can_takeover(self, stock_frames: int, stock_ts_ns: int, stock_counter: int, now_ns: int) -> int | None:
    if self.state != self.WAIT_STOCK or stock_frames < REQUIRED_STOCK_COUNTER_FRAMES or stock_ts_ns <= 0:
      return None

    frame_age_ns = now_ns - stock_ts_ns
    if frame_age_ns <= MIN_STOCK_FRAME_AGE_NS or frame_age_ns > MAX_STOCK_FRAME_AGE_NS:
      return None

    return (int(stock_counter) + 1) % 4

  def refresh_unconfirmed_counter(self, stock_ts_ns: int, stock_counter: int, now_ns: int) -> int | None:
    """Follow the live stock counter if an unconfirmed attempt raced the relay switch."""
    if self.state != self.CONFIRM_IDLE or self.idle_confirmations != 0 or self.expected_counter is None:
      return None

    frame_age_ns = now_ns - stock_ts_ns
    if stock_ts_ns <= 0 or frame_age_ns < 0 or frame_age_ns > MAX_STOCK_FRAME_AGE_NS:
      return None
    if int(stock_counter) == self.expected_counter:
      return None

    return (int(stock_counter) + 1) % 4

  def begin_idle(self, counter: int, sent_ns: int) -> bool:
    if self.state != self.WAIT_STOCK:
      return False
    self.state = self.CONFIRM_IDLE
    self.idle_confirmations = 0
    self.expected_counter = int(counter)
    self.expected_sent_ns = sent_ns
    return True

  def on_idle_sent(self, counter: int, sent_ns: int) -> bool:
    if self.state != self.CONFIRM_IDLE:
      return False
    self.expected_counter = int(counter)
    self.expected_sent_ns = sent_ns
    return True

  def on_loopback(self, confirmed_counter: int, loopback_ts_ns: int) -> bool:
    if self.state != self.CONFIRM_IDLE or self.expected_counter is None:
      return False
    if int(confirmed_counter) != self.expected_counter or loopback_ts_ns < self.expected_sent_ns:
      return False

    self.idle_confirmations += 1
    self.expected_counter = None
    if self.idle_confirmations >= REQUIRED_IDLE_CONFIRMATIONS:
      self.state = self.READY
    return True

  def refresh_loopback(self, now_ns: int, loopback_ts_ns: int) -> bool:
    if self.state != self.READY:
      return False
    if loopback_ts_ns > 0 and (now_ns - loopback_ts_ns) <= MAX_LOOPBACK_AGE_NS:
      return False

    self.state = self.CONFIRM_IDLE
    self.idle_confirmations = 0
    self.expected_counter = None
    self.expected_sent_ns = 0
    return True

  def active_allowed(self) -> bool:
    return self.state == self.READY
