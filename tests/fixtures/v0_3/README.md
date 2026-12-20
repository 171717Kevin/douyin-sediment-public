# v0.3 reference data

Frozen output of the v0.3 code, used to prove that the multi-platform changes keep Douyin data and files unchanged. Do not regenerate these files with newer code.

- `import_schema.sql`: the import tables exactly as v0.3 created them (`IMPORT_SCHEMA` in `src/douyin_wiki/import_batch.py` at commit `ba73424`). Tests build an old-format state database from it before running the migration.
- `inputs.json`: the synthetic favorites passed to the checklist code (two inventories).
- `douyin_checklist_first.md`: v0.3 rendering of the first inventory.
- `douyin_checklist_edited.md`: the same file after simulated user edits (two rows ticked, one remark before the marker and one after it).
- `douyin_checklist_after_refresh.md`: v0.3 output of merging the second inventory into the edited file.

All IDs, titles and URLs are synthetic.
