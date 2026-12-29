"""Unattended STAGING test orchestrator (Phase 2 build; not deployed).

Runs separately from the trading bot. It only ever:
  * reads Alpaca (GET-only module, paper endpoint, *****N70Z guard),
  * reads Postgres (read-only transactions; a read-only role is proposed),
  * reads Railway deployments and writes exactly three test variables on the
    staging bot service (code allowlist - NOT a platform permission),
  * writes its own durable run state to its own volume,
  * sends exception notifications.
It never submits, replaces, cancels or closes broker orders and never
redeploys or restarts the bot.
"""
VERSION = "0.1.0-phase2"
