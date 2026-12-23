"""Database boundary: settings, two role pools, typed events and one event writer."""

from ota_sim.persistence.errors import (
    DatabaseUnavailable,
    PersistenceError,
    SchemaMismatch,
)
from ota_sim.persistence.events import (
    EVENT_SPECS,
    EventPayload,
    EventPayloadMismatch,
    EventPayloadTooLarge,
    EventRecord,
    EventSpec,
    EventType,
    EventVersionMismatch,
    EventVisibility,
    EventVisibilityMismatch,
    EventVisibilityRequired,
    EventWriteError,
    PlaybackSpeed,
    append_event,
    event_spec,
    payload_model_for,
)
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool, create_pools
from ota_sim.persistence.settings import (
    APP_DATABASE_URL_ENV,
    TECHNICIAN_DATABASE_URL_ENV,
    Settings,
    SettingsError,
    load_settings,
)

__all__ = [
    "APP_DATABASE_URL_ENV",
    "EVENT_SPECS",
    "TECHNICIAN_DATABASE_URL_ENV",
    "ApplicationPool",
    "DatabaseUnavailable",
    "EventPayload",
    "EventPayloadMismatch",
    "EventPayloadTooLarge",
    "EventRecord",
    "EventSpec",
    "EventType",
    "EventVersionMismatch",
    "EventVisibility",
    "EventVisibilityMismatch",
    "EventVisibilityRequired",
    "EventWriteError",
    "PersistenceError",
    "PlaybackSpeed",
    "SchemaMismatch",
    "Settings",
    "SettingsError",
    "TechnicianPool",
    "append_event",
    "create_pools",
    "event_spec",
    "load_settings",
    "payload_model_for",
]
