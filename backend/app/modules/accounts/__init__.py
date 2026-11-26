# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Accounts - the unit of isolation (security audit 2026-11-26, phase 2).

An *account* is the firm or customer every business row, file and setting
will belong to. Phase 2 introduces the entity, gives every user exactly one
membership, mints the account id into the ``tenant_id`` JWT claim and
re-hydrates it from the database on every request. It changes no filter:
scoping still reads ``owner_id`` / project membership / ``role == "admin"``
exactly as before. Phase 3 switches the filters; this phase only makes sure
every request already knows its account when that day comes.
"""
