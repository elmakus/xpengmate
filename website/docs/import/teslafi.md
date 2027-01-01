---
title: Legacy TeslaFi CSV import
sidebar_label: TeslaFi
---

This is the legacy CSV reader, not the XPENG Data ZIP importer. Use XPengMate’s history page for XPENG exports. Before a CSV import keep an independently verified database backup, original files and their hashes. Configure the correct time zone once. Only data older than the applicable existing history is imported; a cutoff is reported rather than silently overwriting newer records.

Rows with invalid fields or another vehicle identity are not imported. The report retains a bounded set of file, row and field/reason examples without source values. A gap may leave a summary incomplete. On restart, unchanged completed files can be skipped; an interrupted file restarts from its beginning, not at an exactly-once row offset. Its saved time zone is reused.

Closing or recovering an open session requires ownership by the same import. A date, a vehicle ID or the mere absence of an end time does not identify a session as disposable. A specifically unrepresentable, proven-owned session may be discarded with its rejected-row reason; general database failures and ambiguous ownership do not authorize deletion.

**Discard interrupted import** discards continuation metadata, not already stored history. To retry with changed source files or a different timezone, restore and verify a separate pre-import copy. A live or manually maintained car’s metadata is never adopted for a new CSV run.
