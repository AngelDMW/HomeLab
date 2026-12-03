from datetime import datetime
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

SENTINEL_ROOT = Path(__file__).resolve().parents[1]
if str(SENTINEL_ROOT) not in sys.path:
    sys.path.insert(0, str(SENTINEL_ROOT))

from app import notifier  # noqa: E402


TZ = ZoneInfo("America/Santo_Domingo")


class NotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        notifier.clear_dedup_cache()

    def test_markdown_and_actions_payload_pr_ready(self) -> None:
        payload = notifier.build_notification(
            template="pr_ready",
            context={
                "project_slug": "homelab",
                "ticket_id": 42,
                "title": "Mejorar push ntfy",
                "duration_sec": 125,
                "pr_number": 99,
                "pr_url": "https://github.com/AngelDMW/HomeLab/pull/99",
            },
        )
        self.assertTrue(payload["markdown"])
        self.assertEqual(payload["title"], "Dev Factory · PR #99 listo")
        self.assertIn("- **Proyecto:** `homelab`", payload["message"])
        self.assertIn("`T-#42`", payload["message"])
        self.assertIn("`2m 5s`", payload["message"])
        self.assertEqual(payload["priority"], 3)
        labels = [a["label"] for a in payload["actions"]]
        self.assertIn("Ver PR", labels)
        self.assertIn("Abrir Dev Studio", labels)
        self.assertTrue(all(a["action"] == "view" for a in payload["actions"]))

    def test_quiet_hours_degrades_p3_only(self) -> None:
        night = datetime(2026, 12, 2, 23, 45, tzinfo=TZ)
        early = datetime(2026, 12, 3, 7, 15, tzinfo=TZ)
        day = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)

        self.assertTrue(notifier.is_quiet_hours(now=night))
        self.assertTrue(notifier.is_quiet_hours(now=early))
        self.assertFalse(notifier.is_quiet_hours(now=day))

        self.assertEqual(notifier.effective_priority(3, now=night), 2)
        self.assertEqual(notifier.effective_priority(4, now=night), 4)
        self.assertEqual(notifier.effective_priority(5, now=night), 5)
        self.assertEqual(notifier.effective_priority(3, now=day), 3)

    def test_dedup_cooldown_and_state_transition(self) -> None:
        t0 = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)
        t_10m = datetime(2026, 12, 3, 12, 10, tzinfo=TZ)
        t_60m = datetime(2026, 12, 3, 13, 0, tzinfo=TZ)

        with patch.object(notifier, "send_ntfy_payload", return_value=(True, "status 200")) as mocked:
            r1 = notifier.notify_event(
                template="probe_alert",
                context={"affected": ["Pi-hole"], "ok_count": 15, "total_count": 16},
                dedup_key="probes:health",
                state="degraded",
                now=t0,
            )
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["suppressed"])

            # Same state within 45 min cooldown -> suppressed
            r2 = notifier.notify_event(
                template="probe_alert",
                context={"affected": ["Pi-hole"], "ok_count": 15, "total_count": 16},
                dedup_key="probes:health",
                state="degraded",
                now=t_10m,
            )
            self.assertTrue(r2["suppressed"])

            # State transition degraded -> ok -> NOT suppressed
            r3 = notifier.notify_event(
                template="probe_recovered",
                context={"ok_count": 16, "total_count": 16, "recovered": "Pi-hole"},
                dedup_key="probes:health",
                state="ok",
                now=t_10m,
            )
            self.assertFalse(r3["suppressed"])

            # Same state after > 45 min cooldown -> NOT suppressed
            r4 = notifier.notify_event(
                template="probe_recovered",
                context={"ok_count": 16, "total_count": 16, "recovered": "Pi-hole"},
                dedup_key="probes:health",
                state="ok",
                now=t_60m,
            )
            self.assertFalse(r4["suppressed"])
            self.assertEqual(mocked.call_count, 3)


if __name__ == "__main__":
    unittest.main()
