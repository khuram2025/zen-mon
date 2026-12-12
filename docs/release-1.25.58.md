# ZenPlus 1.25.58

This release includes Windows and Linux agent 1.19.1. No new migration, permissions, or collection settings are required.

## Windows updates

When an operator requests an upgrade in Agent Fleet, the appliance now offers the explicit upgrade command on its own. It keeps the requested version for retries. This prevents older Windows agents from starting the same upgrade twice and returning a misleading command failure.

Agent 1.19.1 also recognizes a repeated request for the version already downloading or starting Setup. It continues to refuse conflicting changes. Command success means that the agent accepted the request. Check the installed version and the final update status after the service restarts. Previous command history remains unchanged.

## Server timeline

Linux startup and shutdown evidence appears under Restarts and shutdowns. Windows events omit those Linux records and retain events from native Windows providers with the same IDs.

## Dashboard

After installing this release, reload any existing dashboard tabs once. From this version onward, open tabs check for a changed dashboard entry point every minute while visible and when they become visible again. A notice lets operators save edits before reloading. An unavailable server during an upgrade does not trigger a reload.

Windows event prerequisites remain read-only. The update does not change auditing, enable command-line collection, or install Sysmon.
