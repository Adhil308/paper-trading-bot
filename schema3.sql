-- Migration 3 (2026-12-29). Store the opportunity score on every decision
-- so the briefing can show score + sentiment per asset, not just gate codes.
-- Applied by zbot/db.py inside one transaction: no BEGIN/COMMIT here.

ALTER TABLE decisions ADD COLUMN score REAL;
