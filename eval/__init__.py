#!/usr/bin/env python3
"""Offline evaluation harness for document-quality and, later, WZ-code labels.

Read-only against the production database: everything this package writes goes
to ``eval/golden/`` (worklists, labelling sheets and, from the filled sheets,
the hand labels) and ``eval/reports/``.
"""
