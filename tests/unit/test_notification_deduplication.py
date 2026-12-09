import unittest

from src.application.services.notification_tracking import NotificationTrackingMixin


class NotificationDeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.plugin = NotificationTrackingMixin()
        self.notification = {"type": "start", "sid": "steam-id", "gameid": "730", "start_time": 1000}

    def test_same_event_to_same_target_is_sent_once_across_umo_updates(self):
        self.assertTrue(self.plugin._should_send_notification(self.notification, "bot:GroupMessage:0_123"))
        self.plugin._finish_notification(self.notification, "bot:GroupMessage:0_123", success=True)
        self.assertFalse(self.plugin._should_send_notification(self.notification, "bot:GroupMessage:999_123"))

    def test_same_event_to_different_targets_is_not_suppressed(self):
        self.assertTrue(self.plugin._should_send_notification(self.notification, "bot:GroupMessage:123"))
        self.assertTrue(self.plugin._should_send_notification(self.notification, "bot:GroupMessage:456"))
        self.assertTrue(self.plugin._should_send_notification(self.notification, "other:GroupMessage:123"))

    def test_different_start_times_are_distinct_events(self):
        self.assertTrue(self.plugin._should_send_notification(self.notification, "bot:GroupMessage:123"))
        next_event = dict(self.notification, start_time=1001)
        self.assertTrue(self.plugin._should_send_notification(next_event, "bot:GroupMessage:123"))

    def test_explicit_event_id_survives_payload_variations(self):
        event = dict(self.notification, _event_id=("start", 1))
        other_source = dict(event, _event_id=["start", 1], start_time=1001)
        self.assertTrue(self.plugin._should_send_notification(event, "bot:GroupMessage:123"))
        self.assertFalse(self.plugin._should_send_notification(other_source, "bot:GroupMessage:123"))
        self.assertTrue(self.plugin._should_send_notification(dict(event, _event_id=("start", 2)), "bot:GroupMessage:123"))


if __name__ == "__main__":
    unittest.main()
