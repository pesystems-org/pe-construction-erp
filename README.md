# PE Construction ERP

A construction cost-estimating ERP built around a **semantic price-matching
engine** for the Bulgarian construction market.

The core problem it solves: the way a site worker or a private bill of
quantities describes a job and the way a public tender or the national norms
books describe the **same work** are rarely the same words. This system parses
BOQs, understands the work semantically (a Bulgarian-language vocabulary layer
with static roots, multi-parent compounds, typed specs and chapter families),
matches each line against a **250,000+-row corpus of real tender prices and
construction norms**, computes market-valid medians from gate-verified voters
only — and flags what it cannot prove instead of guessing.

## What is in this repository

- `backend/app` — FastAPI application: cost-match engine (signature index,
  veto gates, median arbitration, evidence builder), BOQ module, ERP modules
  (projects, files, tenders, chat, geo, takeoff), embedded-PostgreSQL runtime.
- `backend/alembic` — full migration history.
- `backend/tests` — unit tests for the matching and ERP logic.
- `frontend` — React + TypeScript SPA (Vite): BOQ workbench, candidate
  evidence drawer, price-evidence inspector, project management.

**Not included:** the price corpus, tender seeds, databases, env/secrets, and
any client data — evidence and provenance stay private.

## Status

In trial deployment with contractor clients — real bills of quantities being
priced against real tender data.

## Stack

Python / FastAPI / PostgreSQL (embedded) · React / TypeScript / Vite
