"""V1 user-mode filesystem monitoring package."""

from importlib import import_module

_EXPORTS = {
    "AmbiguousRootMigrationError": ("app.monitoring.folder_store", "AmbiguousRootMigrationError"),
    "BigOneEventHandler": ("app.monitoring.event_handler", "BigOneEventHandler"),
    "CoalescingEventQueue": ("app.monitoring.event_queue", "CoalescingEventQueue"),
    "EventProvider": ("app.monitoring.events", "EventProvider"),
    "EventSink": ("app.monitoring.events", "EventSink"),
    "EventType": ("app.monitoring.events", "EventType"),
    "FolderStore": ("app.monitoring.folder_store", "FolderStore"),
    "FolderValidationResult": ("app.monitoring.path_validator", "FolderValidationResult"),
    "IndexingWorker": ("app.monitoring.worker", "IndexingWorker"),
    "MonitorEvent": ("app.monitoring.events", "MonitorEvent"),
    "MonitorManager": ("app.monitoring.monitor_manager", "MonitorManager"),
    "PathValidator": ("app.monitoring.path_validator", "PathValidator"),
    "ReconcileReport": ("app.monitoring.reconciler", "ReconcileReport"),
    "Reconciler": ("app.monitoring.reconciler", "Reconciler"),
    "ReconciliationQueue": ("app.monitoring.reconcile_queue", "ReconciliationQueue"),
    "WatchdogWatcher": ("app.monitoring.watcher", "WatchdogWatcher"),
}

__all__ = sorted(_EXPORTS.keys())


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(import_module(mod_name), attr_name)
    globals()[name] = value
    return value
