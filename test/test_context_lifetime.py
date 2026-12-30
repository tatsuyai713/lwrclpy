"""Context ownership and cleanup without allocating native participants."""

import asyncio
import gc
import unittest
import weakref
from unittest.mock import patch

from lwrclpy import context as core


class ContextLifetimeTests(unittest.TestCase):
    def test_unused_context_does_not_remain_live_until_process_exit(self):
        context = core.Context()
        context.init()
        ref = weakref.ref(context)
        del context
        gc.collect()
        self.assertIsNone(ref())

    def test_native_owner_lives_until_shutdown(self):
        with patch.object(core, "fastdds") as dds, patch.object(core, "_retired_participants", []):
            participant = dds.DomainParticipantFactory.get_instance().create_participant.return_value
            context = core.Context()
            context.init()
            self.assertIs(context.get_participant(), participant)
            ref = weakref.ref(context)
            del context
            gc.collect()
            self.assertIsNotNone(ref())
            self.assertTrue(ref().try_shutdown())
            self.assertEqual(core._retired_participants, [participant])
            participant.delete_contained_entities.assert_not_called()
            gc.collect()
            self.assertIsNone(ref())

    def test_cancelled_cleanup_does_not_skip_remaining_handlers(self):
        events = []

        class Cancelled:
            def destroy(self):
                raise asyncio.CancelledError()

        context = core.Context()
        context.init()
        entity = Cancelled()
        context.track_entity(entity)
        context.on_shutdown(entity.destroy)
        context.on_shutdown(lambda: events.append("finished"))
        self.assertTrue(context.try_shutdown())
        self.assertEqual(events, ["finished"])
        self.assertFalse(context.try_shutdown())
